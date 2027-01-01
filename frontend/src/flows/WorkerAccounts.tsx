/**
 * A person's own accounts on the source worker profiles a collection approves, from the
 * Sources list. A profile a person authorizes is connected here: the start answers the
 * authorization server's address and the browser leaves for it. A profile an operator
 * provisions takes the connection's ID and generation, as the operator gave them, and
 * enrolls it: the two are checked for their shape alone, sent as typed and kept only
 * while the dialog is open. A connected account is
 * disconnected, which ends Loom's reads at once and keeps the stored copies, and opens the
 * panel of what its server supports, which a person reads before choosing how a source is
 * read. A caller who may add sources to the collection registers a worker source from a
 * connected account's row. The dialog shows ids only. Loaded on first use, behind `lazy()`.
 */
import { lazy, Suspense, useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { startWorkerConnect } from "../api/connections";
import {
  disconnectWorkerAccount,
  enrollWorkerAccount,
  listWorkerAccounts,
  type WorkerAccountChoice,
  type WorkerAccountIds,
  type WorkerProfileCursor,
} from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import { fieldError, Loading } from "../components/ui";
import { ListPager } from "../components/ui/ListPager";
import { ListState } from "../components/ui/ListState";
import { Modal } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { writeWarning } from "../lib/errors";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { goToConnectionConsent } from "../lib/navigation";
import { isOpAbsent } from "../lib/opAbsent";
import { WORKER_MODE_WORDS, workerAccountStatusWords, workerEnrollStatusWords } from "../lib/workerStatusWords";

const WorkerCapabilitiesDialog = lazy(() =>
  import("./WorkerCapabilities").then((m) => ({ default: m.WorkerCapabilitiesDialog })),
);
const WorkerSourceAddDialog = lazy(() =>
  import("./WorkerSourceAdd").then((m) => ({ default: m.WorkerSourceAddDialog })),
);

const PAGE_SIZE = 20;

const KEPT =
  "Loom stops reading with this account now. Sources that read through it stop; their stored copies are kept, are not served, and are removed when you retire the source.";

// What each `credential` word of a disconnect means for the person who asked.
const DISCONNECTED = new Map([
  ["deleted", "The stored token was deleted."],
  ["kept", "The credential stays with your operator: ask them to delete it."],
  ["pending", "Loom has stopped reading. The worker has not confirmed the deletion yet: try again."],
  ["none", "You have no account on this profile here."],
]);

const NO_CONNECT = "Connecting is not available here";

/** What the accounts list says on a server without the op. */
export const ACCOUNTS_ABSENT = "Worker accounts are not available on this deployment yet.";

// The shapes the server's input model takes of a connection's ID and generation: a UUID,
// and a whole number from 1 to the largest a store holds. They are checked so that a
// slip is said under its field; the server judges everything else.
const CONNECTION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const GENERATION = /^[1-9][0-9]{0,18}$/;
const LARGEST_GENERATION = 9223372036854775807n;
const isConnectionId = (text: string) => CONNECTION_ID.test(text);
const isGeneration = (text: string) => GENERATION.test(text) && BigInt(text) <= LARGEST_GENERATION;
const ID_SHAPE = "A connection ID looks like 6f1c9a52-3d0e-4c1b-9a7e-2b8f4d5e6a10.";
const GENERATION_SHAPE = "A generation is a whole number from 1 to 9223372036854775807.";

/** What is typed into the one row being enrolled. `checked`: a press found a malformed
 *  value, so each field says its problem. */
type Typed = { key: string; id: string; generation: string; checked: boolean };

type Page =
  | { kind: "loading" }
  | { kind: "ready"; rows: WorkerAccountChoice[]; more: boolean }
  | { kind: "refused"; words: string }
  | { kind: "error"; error: unknown };

const rowKey = (row: WorkerAccountChoice) => `${row.worker_id}/${row.profile_digest}`;

/** An id as a row shows it. */
export const shortId = (id: string) => (id.length > 12 ? `${id.slice(0, 8)}…` : id);

/** An id's first characters; the whole id is the element's title. */
function ShortId({ id }: { id: string }) {
  return (
    <code className="font-mono" title={id}>
      {shortId(id)}
    </code>
  );
}

export function WorkerAccountsDialog({
  org,
  namespace,
  canAdd = false,
  onAdded,
  onClose,
}: {
  org: string;
  namespace: string;
  /** The caller may add sources to this collection: a connected account offers Add a source. */
  canAdd?: boolean;
  /** A worker source was added, or the answer of its save was lost: the list is read again. */
  onAdded?: () => void;
  onClose: () => void;
}) {
  const mounted = useMounted();
  const headingId = useId();
  const [page, setPage] = useState(0);
  // Where each page starts: the cursor the page before it answered.
  const cursors = useRef<(WorkerProfileCursor | null)[]>([null]);
  const [nonce, setNonce] = useState(0);
  const [state, setState] = useState<Page>({ kind: "loading" });
  const [reading, setReading] = useState(true);
  // The latest message, in the dialog's live region.
  const [said, setSaid] = useState("");
  // The row a connect, an enrollment or a disconnect is running on.
  const [busy, setBusy] = useState<string | null>(null);
  // One row is typed into at a time, and the values are dropped when the dialog closes.
  const [typed, setTyped] = useState<Typed | null>(null);
  // Rows whose start was refused, and rows whose disconnect the worker has not confirmed.
  const [noConnect, setNoConnect] = useState<ReadonlySet<string>>(new Set());
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set());
  // The connected account whose server's capabilities are open.
  const [supports, setSupports] = useState<WorkerAccountIds | null>(null);
  // The connected account a worker source is being registered on, with what its profile
  // approves.
  const [adding, setAdding] = useState<{ account: WorkerAccountIds; row: WorkerAccountChoice } | null>(null);
  // A preview found that this server registers no worker source: Add a source is not
  // offered again while the dialog stays open. No call says it before the first preview.
  const [addUnserved, setAddUnserved] = useState(false);

  useAbortableEffect(
    async (signal, live) => {
      setReading(true);
      try {
        const out = await listWorkerAccounts(
          org,
          namespace,
          { limit: PAGE_SIZE, after: cursors.current[page] },
          { signal },
        );
        if (!live()) return;
        if (out.status !== "ok") {
          setState({ kind: "refused", words: workerAccountStatusWords(out.status) });
          return;
        }
        cursors.current[page + 1] = out.next_page ?? null;
        setState({ kind: "ready", rows: out.profiles ?? [], more: !!out.next_page });
      } catch (e) {
        if (!live()) return;
        setState(isOpAbsent(e) ? { kind: "refused", words: ACCOUNTS_ABSENT } : { kind: "error", error: e });
      } finally {
        if (live()) setReading(false);
      }
    },
    [org, namespace, page, nonce],
  );

  const connect = async (row: WorkerAccountChoice) => {
    const key = rowKey(row);
    setBusy(key);
    try {
      const out = await startWorkerConnect({
        org,
        namespace,
        worker_id: row.worker_id,
        profile_digest: row.profile_digest,
      });
      if (!mounted.current) return;
      if (out.status === "ok" && out.authorization_url) goToConnectionConsent(out.authorization_url);
      else setNoConnect((rows) => new Set(rows).add(key));
    } catch {
      // A server without the route, a refusal and a failed request read alike.
      if (mounted.current) setNoConnect((rows) => new Set(rows).add(key));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const enroll = async (row: WorkerAccountChoice, values: Typed) => {
    const connectionId = values.id.trim();
    const connectionGeneration = values.generation.trim();
    if (!isConnectionId(connectionId) || !isGeneration(connectionGeneration)) {
      setTyped({ ...values, checked: true });
      return;
    }
    setBusy(values.key);
    setSaid("");
    try {
      // The generation goes as its typed digits: a number would round one above 2^53.
      const out = await enrollWorkerAccount(org, namespace, {
        workerId: row.worker_id,
        profileDigest: row.profile_digest,
        connectionId,
        connectionGeneration,
      });
      if (!mounted.current) return;
      setSaid(workerEnrollStatusWords(out.status));
      if (out.status !== "ok") return;
      // The page read again shows the row connected, without its fields.
      setTyped(null);
      setNonce((n) => n + 1);
    } catch (e) {
      if (!mounted.current) return;
      setSaid(isOpAbsent(e) ? "Enrolling is not available on this deployment yet." : humanizeError(e));
      // The answer did not arrive, so the account may be connected: the page is read
      // again and shows what it answers. A row still not connected keeps what was typed.
      if (writeWarning(e)) setNonce((n) => n + 1);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const disconnect = async (row: WorkerAccountChoice, confirmed: boolean) => {
    const key = rowKey(row);
    if (
      !confirmed &&
      !(await confirmAction({
        title: "Disconnect this account?",
        message: KEPT,
        confirmLabel: "Disconnect",
        danger: true,
      }))
    )
      return;
    if (!mounted.current) return;
    setBusy(key);
    setSaid("");
    try {
      const out = await disconnectWorkerAccount(org, namespace, row.worker_id, row.profile_digest);
      if (!mounted.current) return;
      if (out.status !== "ok") {
        setSaid(workerAccountStatusWords(out.status));
        return;
      }
      const credential = out.credential ?? "none";
      setSaid(DISCONNECTED.get(credential) ?? credential);
      const waits = credential === "pending";
      setPending((rows) => {
        const next = new Set(rows);
        if (waits) next.add(key);
        else next.delete(key);
        return next;
      });
      // Loom's half is done: the page is read again, except while the worker's half waits.
      if (!waits) setNonce((n) => n + 1);
    } catch (e) {
      if (mounted.current) setSaid(isOpAbsent(e) ? workerAccountStatusWords("unavailable") : humanizeError(e));
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  const rows = state.kind === "ready" ? state.rows : [];
  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title="Worker accounts"
      description="The source worker profiles this collection approves, and your own account on each."
      className="w-full max-w-[720px]"
    >
      <p aria-live="polite" className="min-h-5 text-sm">
        {said}
      </p>
      <h3 id={headingId} tabIndex={-1} className="sr-only">
        Approved profiles
      </h3>
      {state.kind === "loading" && <Loading label="Loading worker accounts" />}
      {state.kind === "refused" && (
        <p role="status" className="text-sm text-text-muted">
          {state.words}
        </p>
      )}
      {state.kind === "error" && (
        <ListState
          kind="error"
          things="worker accounts"
          error={state.error}
          onRetry={() => {
            setState({ kind: "loading" });
            setNonce((n) => n + 1);
          }}
        />
      )}
      {state.kind === "ready" && rows.length === 0 && page === 0 && (
        <ListState kind="empty" icon="connect" title="No worker profile is approved for this collection" />
      )}
      {rows.length > 0 && (
        <ul className="divide-y divide-border" aria-labelledby={headingId} aria-busy={reading || undefined}>
          {rows.map((row) => {
            const key = rowKey(row);
            const person = row.authorization === "person";
            const acting = busy === key;
            // Loom revoked the account and the worker has not confirmed its deletion: a
            // read of the page answers the row as not connected, and it still asks again.
            const waiting = pending.has(key);
            const connectionId = row.connection_id;
            // A server that does not say whether the worker enrolls shows the fields.
            const enrolls = !row.account_linked && !person && row.enrollment_configured !== false;
            const values = typed?.key === key ? typed : { key, id: "", generation: "", checked: false };
            return (
              <li key={key} className="py-3 text-sm">
                {/* The row's controls are one group, named by its worker and profile. */}
                <fieldset
                  aria-labelledby={`${headingId}-${key}`}
                  className="m-0 flex min-w-0 flex-wrap items-start gap-3 border-0 p-0"
                >
                  <div className="min-w-0 flex-1 basis-60 space-y-1">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      <span id={`${headingId}-${key}`}>
                        Worker <ShortId id={row.worker_id} />, profile <ShortId id={row.profile_digest} />
                      </span>
                      <Badge
                        text={row.account_linked ? "Connected" : "Not connected"}
                        state={row.account_linked ? "success" : "neutral"}
                        size="sm"
                      />
                    </div>
                    <p className="m-0 text-xs text-text-muted">
                      Approved for{" "}
                      {row.approved_modes.map((mode) => WORKER_MODE_WORDS.get(mode) ?? mode).join(", ") || "no mode"}
                      {row.approved_team_access ? "; team reads approved" : "; team reads not approved"}
                    </p>
                    {!row.account_linked && !person && !enrolls && (
                      <p className="m-0">This worker cannot enroll accounts now. Ask your operator.</p>
                    )}
                    {enrolls && <EnrollFields values={values} off={busy !== null} onChange={setTyped} />}
                    <p aria-live="polite" className="m-0 text-text-muted">
                      {noConnect.has(key) ? NO_CONNECT : ""}
                    </p>
                  </div>
                  {!row.account_linked && person && !waiting && (
                    <Button
                      type="secondary"
                      htmlType="button"
                      loading={acting}
                      disabled={busy !== null}
                      onClick={() => void connect(row)}
                    >
                      Connect my account
                    </Button>
                  )}
                  {enrolls && (
                    <Button
                      type="secondary"
                      htmlType="button"
                      loading={acting}
                      disabled={busy !== null || !values.id.trim() || !values.generation.trim()}
                      onClick={() => void enroll(row, values)}
                    >
                      Enroll connection
                    </Button>
                  )}
                  {/* The account is never chosen in the dialog: it is this row's. */}
                  {canAdd &&
                    !addUnserved &&
                    !waiting &&
                    row.account_linked &&
                    connectionId &&
                    row.approved_modes.some((mode) => WORKER_MODE_WORDS.has(mode)) && (
                      <Button
                        type="secondary"
                        htmlType="button"
                        onClick={() =>
                          setAdding({
                            account: { workerId: row.worker_id, profileDigest: row.profile_digest, connectionId },
                            row,
                          })
                        }
                      >
                        Add a source
                      </Button>
                    )}
                  {/* The server answers this for the caller's own connection alone. */}
                  {row.account_linked && connectionId && (
                    <Button
                      type="secondary"
                      htmlType="button"
                      onClick={() =>
                        setSupports({ workerId: row.worker_id, profileDigest: row.profile_digest, connectionId })
                      }
                    >
                      What this server supports
                    </Button>
                  )}
                  {(row.account_linked || waiting) && (
                    <Button
                      type={waiting ? "secondary" : "danger"}
                      htmlType="button"
                      loading={acting}
                      disabled={busy !== null}
                      onClick={() => void disconnect(row, waiting)}
                    >
                      {waiting ? "Try again" : "Disconnect"}
                    </Button>
                  )}
                </fieldset>
              </li>
            );
          })}
        </ul>
      )}
      {state.kind === "ready" && (
        <ListPager
          label="Worker account pages"
          page={page}
          pageSize={PAGE_SIZE}
          shown={reading ? 0 : rows.length}
          // The op answers no count: the last page says where the list ends.
          total={reading || state.more ? undefined : page * PAGE_SIZE + rows.length}
          busy={reading}
          onPage={setPage}
          topId={headingId}
        />
      )}
      {supports && (
        <Suspense fallback={null}>
          <WorkerCapabilitiesDialog org={org} namespace={namespace} {...supports} onClose={() => setSupports(null)} />
        </Suspense>
      )}
      {adding && (
        <Suspense fallback={null}>
          <WorkerSourceAddDialog
            open
            org={org}
            namespace={namespace}
            account={adding.account}
            approvedModes={adding.row.approved_modes}
            approvedTeamAccess={adding.row.approved_team_access}
            onOpenChange={(v) => {
              if (!v) setAdding(null);
            }}
            onAdded={() => onAdded?.()}
            onUnserved={() => setAddUnserved(true)}
          />
        </Suspense>
      )}
    </Modal>
  );
}

/** The two values an operator gives for a connection, each with its problem under it once
 *  a press found one. They are drawn as text and held by the dialog. */
function EnrollFields({ values, off, onChange }: { values: Typed; off: boolean; onChange: (next: Typed) => void }) {
  const id = useId();
  const bad = (shape: (text: string) => boolean, text: string) => values.checked && !shape(text.trim());
  return (
    <div className="space-y-2">
      <p className="m-0">Your operator provisions this connection and gives you its ID and generation.</p>
      <TextField
        label="Connection ID"
        className="font-mono"
        spellCheck={false}
        autoComplete="off"
        value={values.id}
        disabled={off}
        onChange={(text) => onChange({ ...values, id: text })}
        {...fieldError(`${id}-id`, bad(isConnectionId, values.id) && ID_SHAPE)}
      />
      <TextField
        label="Generation"
        inputMode="numeric"
        autoComplete="off"
        value={values.generation}
        disabled={off}
        onChange={(text) => onChange({ ...values, generation: text })}
        {...fieldError(`${id}-generation`, bad(isGeneration, values.generation) && GENERATION_SHAPE)}
      />
    </div>
  );
}
