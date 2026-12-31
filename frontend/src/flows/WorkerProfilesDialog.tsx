/**
 * What a collection approves on the source worker profiles its operator provisions, from
 * the Sources list, for the collection's administrator. A row is a profile as the server
 * answers it: its two ids whole, since the administrator compares them with what the
 * operator gave, what the operator allows and states, and the modes and team reads the
 * collection approves. Every write of an approval ends the sources registered on the
 * profile, so nothing is saved on a tick: a change is one confirmed press, its
 * confirmation says what ends, and it names the generation the list answered, as text.
 * After every answer the page is read again, so a row shows what the server holds. The
 * server decides who may read and who may change: the dialog checks nothing in its
 * place. Each row also says what its spec is proven to do, when the server reports it.
 * Opened from a source's Contract section (`forSource`), every profile with another digest
 * than the source's offers Qualify as a revision of the source. Loaded on first use, behind
 * `lazy()`.
 */
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import {
  approveWorkerProfile,
  listWorkerProfiles,
  requestQualification,
  type WorkerProfileChoice,
  type WorkerProfileCursor,
  type WorkerSpecSummary,
} from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import { Loading, Summary } from "../components/ui";
import { ListPager } from "../components/ui/ListPager";
import { ListState } from "../components/ui/ListState";
import { Modal } from "../components/ui/Modal";
import { wordLabels } from "../lib/catalogCard";
import { humanizeError, refusalLine } from "../lib/errorWords";
import { andList, listTimeTitle } from "../lib/format";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { NotAppliedError, requireApplied } from "../lib/notApplied";
import { isOpAbsent } from "../lib/opAbsent";
import { WORKER_MODE_WORDS, workerApprovalStatusWords, workerModeLabel } from "../lib/workerStatusWords";

const PAGE_SIZE = 20;

const ABSENT = "Worker profiles are not available on this deployment yet.";

// What any write of an approval does, a revoke included: a registration holds the
// generation it was made under, and every write takes a new one.
const ENDS =
  "Every source already registered on this profile in this collection ends, whatever you change: its live reads are refused, and a source that keeps copies is retired and its copies are queued for removal.";

type Page =
  | { kind: "loading" }
  // `page` is the page the rows were read for: the pager can move before the next answer.
  | { kind: "ready"; page: number; rows: WorkerProfileChoice[]; more: boolean }
  | { kind: "refused"; words: string }
  | { kind: "error"; error: unknown };

/** What a row's checkboxes hold. */
interface Ticks {
  modes: ReadonlySet<string>;
  team: boolean;
}

const rowKey = (row: WorkerProfileChoice) => `${row.worker_id}/${row.profile_digest}`;

/** The modes as a sentence names them; a mode this dashboard does not know as sent. */
const modeWords = (modes: string[]) => andList(modes.map((mode) => WORKER_MODE_WORDS.get(mode) ?? mode));

function approvalBadge(row: WorkerProfileChoice): { text: string; state: BadgeState } {
  // First: the list answers a profile the operator removed only while its approval is
  // active, with no approved mode, so it would read as an approval that allows nothing.
  if (row.provisioned_modes.length === 0) return { text: "No longer provisioned", state: "warning" };
  if (row.approved_modes.length > 0) return { text: "Approved", state: "success" };
  if (row.approval_active) return { text: "Approval allows nothing now", state: "warning" };
  return { text: "Not approved", state: "neutral" };
}

/** What a first approval of `modes` lets people do on the profile, as the server answers
 *  them: an account is connected only where the worker enrolls accounts, and a source is
 *  added, and read by other members, only while live reads is among the approved modes.
 *  Where the worker enrolls none, a writer and a reader each need an account connected
 *  before. */
function allows(row: WorkerProfileChoice, modes: string[], team: boolean): string {
  const enrolls = row.enrollment_configured;
  const account = enrolls
    ? "Members of this collection can then connect their own account on this profile"
    : "No account can be connected on this profile until its operator configures enrollment";
  if (!modes.includes("live"))
    return `${account}. No source can be added on it until the approval includes live reads.`;
  const adds = `can add sources that read through it, for ${modeWords(modes)}.`;
  if (enrolls)
    return (
      `${account}, and its writers ${adds}` +
      (team ? " Other members can read a live source through their own accounts." : "")
    );
  return (
    `${account}. A writer whose account is already connected on it ${adds}` +
    (team ? " Other members whose accounts are already connected can read a live source through them." : "")
  );
}

/** What the deployment serves of an approval only while its operator has turned it on: a
 *  source in a mode that keeps copies, which is every mode but live reads, and team reads
 *  where the message names them. The list answers neither switch, so the sentence says
 *  where each is served; live reads alone need neither, and the sentence is absent. */
function servedWhere(modes: string[], team: boolean): string {
  const copies = modes.some((mode) => mode !== "live");
  if (copies && team)
    return " Sources that keep copies, and team reads, are served only where your operator has turned them on for this deployment.";
  if (copies)
    return " A source that keeps copies is served only where your operator has turned that on for this deployment.";
  return team ? " Team reads are served only where your operator has turned them on for this deployment." : "";
}

/** What a change asks before it is sent: no mode is a revoke. Each message opens with the
 *  row's two ids, whole, and says only what the server then does; an approval ends with
 *  what of it the deployment serves only where its operator has turned it on. */
function confirmation(row: WorkerProfileChoice, modes: string[], team: boolean) {
  const named = `Worker ${row.worker_id}, profile ${row.profile_digest}.`;
  if (modes.length === 0)
    return {
      title: "Revoke this approval?",
      // The write changes the approval alone: an account stays until its person ends it.
      message: `${named} Members can no longer connect an account or add a source on this profile here. ${ENDS} Accounts already connected stay connected at the worker until each person disconnects theirs.`,
      confirmLabel: "Revoke approval",
      danger: true,
    };
  const live = modes.includes("live");
  // Team reads are named, and read, only with live reads.
  const served = servedWhere(modes, live && team);
  if (row.approval_active)
    return {
      title: "Change this approval?",
      message:
        `${named} The approval will then allow ${modeWords(modes)}${live && team ? ", with team reads" : ""}. ${ENDS} ` +
        (live
          ? "An owner adds the source again under the new approval."
          : "No source can be added on this profile until the approval includes live reads.") +
        served,
      confirmLabel: "Change approval",
      danger: true,
    };
  return {
    title: "Approve this profile?",
    message: `${named} ${allows(row, modes, team)}${served}`,
    confirmLabel: "Approve",
  };
}

/** The source a Contract section opened the dialog for: its name, the digest of the spec
 *  it is assigned, and what follows a recorded request to qualify another digest. */
export interface ForSource {
  name: string;
  assignedDigest: string;
  onRequested: (digest: string) => void;
}

export function WorkerProfilesDialog({
  org,
  namespace,
  layer,
  forSource,
  onClose,
}: {
  org: string;
  namespace: string;
  /** Opened over another dialog: one layer up. */
  layer?: "dialog" | "confirm";
  forSource?: ForSource;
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
  // The row a change is running on, and which of its two buttons sent it.
  const [busy, setBusy] = useState<{ key: string; revoking: boolean } | null>(null);
  // Unsaved ticks, by row. A tick is made against the generation shown, so every read's
  // answer drops them all.
  const [ticks, setTicks] = useState<ReadonlyMap<string, Ticks>>(new Map());
  // Closed, the dialog dismisses its open confirmation, so none stays over another page.
  const gone = useRef<AbortController | null>(null);
  useEffect(() => {
    const leaving = new AbortController();
    gone.current = leaving;
    return () => leaving.abort();
  }, []);

  useAbortableEffect(
    async (signal, live) => {
      setReading(true);
      try {
        const out = await listWorkerProfiles(
          org,
          namespace,
          { limit: PAGE_SIZE, after: cursors.current[page] },
          { signal },
        );
        if (!live()) return;
        setTicks(new Map());
        if (out.status !== "ok") {
          setState({ kind: "refused", words: workerApprovalStatusWords(out.status, "list") });
          return;
        }
        cursors.current[page + 1] = out.next_page ?? null;
        setState({ kind: "ready", page, rows: out.profiles ?? [], more: !!out.next_page });
      } catch (e) {
        if (!live()) return;
        setState(isOpAbsent(e) ? { kind: "refused", words: ABSENT } : { kind: "error", error: e });
      } finally {
        if (live()) setReading(false);
      }
    },
    [org, namespace, page, nonce],
  );

  const send = async (row: WorkerProfileChoice, modes: string[], team: boolean) => {
    if (!(await confirmAction({ ...confirmation(row, modes, team), signal: gone.current?.signal }))) return;
    const revoking = modes.length === 0;
    setBusy({ key: rowKey(row), revoking });
    setSaid("");
    try {
      const out = await approveWorkerProfile(org, namespace, {
        workerId: row.worker_id,
        profileDigest: row.profile_digest,
        modes,
        teamAccess: team,
        expectedGeneration: row.approval_generation,
      });
      if (!mounted.current) return;
      const saved = revoking ? "Approval revoked." : "Approval saved.";
      setSaid(out.status === "ok" ? saved : workerApprovalStatusWords(out.status, "change"));
    } catch (e) {
      if (mounted.current) setSaid(isOpAbsent(e) ? ABSENT : humanizeError(e));
    } finally {
      if (mounted.current) {
        setBusy(null);
        // Whatever the answer, the page is read again from its own cursor, and the change
        // is never sent again from here: the op is not idempotent, and a change whose
        // answer was lost reads `stale` when the person tries again. The read is marked
        // with the answer, so no row takes a tick or a change between the two: until its
        // answer a row shows what was read before the change.
        setReading(true);
        setNonce((n) => n + 1);
      }
    }
  };

  const rows = state.kind === "ready" ? state.rows : [];
  return (
    <Modal
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={forSource ? `Worker profiles: ${forSource.name}` : "Worker profiles"}
      description="The source worker profiles your operator provisions for this organization, and what this collection approves on each."
      className="w-full max-w-[720px]"
      layer={layer}
    >
      <p aria-live="polite" className="min-h-5 text-sm">
        {said}
      </p>
      <h3 id={headingId} tabIndex={-1} className="sr-only">
        Profiles and approvals
      </h3>
      {state.kind === "loading" && <Loading label="Loading worker profiles" />}
      {state.kind === "refused" && (
        <p role="status" className="text-sm text-text-muted">
          {state.words}
        </p>
      )}
      {state.kind === "error" && (
        <ListState
          kind="error"
          things="worker profiles"
          error={state.error}
          onRetry={() => {
            setState({ kind: "loading" });
            setNonce((n) => n + 1);
          }}
        />
      )}
      {state.kind === "ready" && state.page === 0 && rows.length === 0 && (
        <ListState kind="empty" icon="connect" title="No worker profile is provisioned for this organization" />
      )}
      {rows.length > 0 && (
        <ul className="divide-y divide-border" aria-labelledby={headingId} aria-busy={reading || undefined}>
          {rows.map((row) => {
            const key = rowKey(row);
            const acting = busy?.key === key ? busy : null;
            return (
              <li key={key} className="py-3 text-sm">
                <ProfileRow
                  row={row}
                  ticks={ticks.get(key) ?? { modes: new Set(row.approved_modes), team: row.approved_team_access }}
                  // No row takes a tick or a change while one runs or the page is read.
                  off={busy !== null || reading}
                  saving={acting !== null && !acting.revoking}
                  revoking={acting !== null && acting.revoking}
                  onTicks={(next) => setTicks((all) => new Map(all).set(key, next))}
                  onSend={(modes, team) => void send(row, modes, team)}
                >
                  {forSource && <RevisionRequest org={org} namespace={namespace} row={row} source={forSource} />}
                </ProfileRow>
              </li>
            );
          })}
        </ul>
      )}
      {state.kind === "ready" && (
        <ListPager
          label="Worker profile pages"
          page={page}
          pageSize={PAGE_SIZE}
          shown={reading ? 0 : rows.length}
          // The op answers no count: the last page says where the list ends, and a later
          // page that reads empty after a change is then past it, so the pager steps back.
          total={reading || state.more ? undefined : page * PAGE_SIZE + rows.length}
          busy={reading}
          onPage={setPage}
          topId={headingId}
        />
      )}
    </Modal>
  );
}

/** One profile: a group named by its two ids, so its checkboxes and buttons, which every
 *  row repeats, are announced inside their profile. */
function ProfileRow({
  row,
  ticks,
  off,
  saving,
  revoking,
  onTicks,
  onSend,
  children,
}: {
  row: WorkerProfileChoice;
  ticks: Ticks;
  off: boolean;
  saving: boolean;
  revoking: boolean;
  onTicks: (next: Ticks) => void;
  /** Ask, then send, these modes in the row's order; none is a revoke. */
  onSend: (modes: string[], team: boolean) => void;
  /** What the row adds for the source the dialog was opened for. */
  children?: ReactNode;
}) {
  const labelId = useId();
  const provisioned = row.provisioned_modes.length > 0;
  const badge = approvalBadge(row);
  const modes = row.provisioned_modes.filter((mode) => ticks.modes.has(mode));
  // Team reads belongs to a mode, on a profile whose operator allows it.
  const team = row.provisioned_team_access && modes.length > 0 && ticks.team;
  const changed =
    modes.length !== row.approved_modes.length ||
    modes.some((mode) => !row.approved_modes.includes(mode)) ||
    team !== row.approved_team_access;
  const tick = (mode: string, on: boolean) => {
    const next = new Set(ticks.modes);
    if (on) next.add(mode);
    else next.delete(mode);
    // The last mode unticked clears team reads with it.
    onTicks({ modes: next, team: next.size > 0 && ticks.team });
  };
  return (
    <fieldset aria-labelledby={labelId} className="m-0 min-w-0 space-y-2 border-0 p-0">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span id={labelId} className="min-w-0 break-all">
          Worker <code className="font-mono">{row.worker_id}</code>, profile{" "}
          <code className="font-mono">{row.profile_digest}</code>
        </span>
        <Badge text={badge.text} state={badge.state} size="sm" />
      </div>
      {provisioned ? (
        <>
          <p className="m-0 text-xs text-text-muted">
            Your operator allows {modeWords(row.provisioned_modes)}; team reads{" "}
            {row.provisioned_team_access ? "allowed" : "not allowed"}.
          </p>
          {!row.enrollment_configured && (
            <p className="m-0 text-xs text-text-muted">This worker cannot enroll accounts.</p>
          )}
          {row.fields === null && (
            <p className="m-0 text-xs text-text-muted">Your operator states no field profile for this profile.</p>
          )}
          {row.fields && <FieldStatement fields={row.fields} />}
          <SpecLines spec={row.spec} />
          <fieldset className="m-0 min-w-0 border-0 p-0">
            <legend className="mb-1.5 block p-0 text-xs font-medium text-text-muted">Approve for</legend>
            <div className="flex flex-wrap gap-x-4 gap-y-2">
              {row.provisioned_modes.map((mode) => (
                <Checkbox
                  key={mode}
                  label={workerModeLabel(mode)}
                  checked={ticks.modes.has(mode)}
                  disabled={off}
                  onCheckedChange={(checked) => tick(mode, checked === true)}
                />
              ))}
              {row.provisioned_team_access && (
                <Checkbox
                  label="Team reads"
                  checked={team}
                  disabled={off || modes.length === 0}
                  onCheckedChange={(checked) => onTicks({ modes: ticks.modes, team: checked === true })}
                />
              )}
            </div>
          </fieldset>
          <p aria-live="polite" className="m-0 text-xs text-text-muted">
            {row.approved_modes.length > 0 && modes.length === 0
              ? "Tick a mode to approve, or revoke the approval."
              : ""}
          </p>
        </>
      ) : (
        <p className="m-0">Your operator no longer provisions this profile. Its approval is still stored: revoke it.</p>
      )}
      <div className="flex flex-wrap gap-2">
        {provisioned && (
          <Button
            type="secondary"
            htmlType="button"
            loading={saving}
            disabled={off || !changed || modes.length === 0}
            onClick={() => onSend(modes, team)}
          >
            Save approval
          </Button>
        )}
        {row.approval_active && (
          <Button type="danger" htmlType="button" loading={revoking} disabled={off} onClick={() => onSend([], false)}>
            Revoke approval
          </Button>
        )}
      </div>
      {children}
    </fieldset>
  );
}

/** What the operator states a profile lets leave its worker, closed until it is asked
 *  for. The strings come from the operator's routes file: each is drawn as text, never as
 *  markup or a link. */
function FieldStatement({ fields }: { fields: { keep: string[]; redact: string[] } }) {
  return (
    <details className="text-xs">
      <Summary className="text-text-muted hover:text-text">What leaves the worker</Summary>
      <div className="mt-1 space-y-1">
        <p className="m-0 text-text-muted">
          Your operator states this. Loom shows it and does not enforce it: the worker applies its own configuration.
        </p>
        <Stated label="Kept paths" items={fields.keep} />
        <Stated label="Redactions" items={fields.redact} />
      </div>
    </details>
  );
}

function Stated({ label, items }: { label: string; items: string[] }) {
  return (
    <div>
      <p className="m-0 text-text-muted">{label}</p>
      {items.length > 0 ? (
        <ul aria-label={label} className="m-0 list-none space-y-0.5 p-0">
          {items.map((item, at) => (
            <li key={`${at}:${item}`}>
              <code className="break-all font-mono">{item}</code>
            </li>
          ))}
        </ul>
      ) : (
        <p className="m-0">None</p>
      )}
    </div>
  );
}

const TRANSPORT_WORDS: Readonly<Record<string, string>> = { http: "HTTP", mcp: "MCP" };

/** What a profile's spec is proven to do, from the newest qualification report of its
 *  digest on a source of this collection: its computed ceiling, each data set's ceiling and
 *  declared words (labelled as the Contract section labels them), the upstream API version
 *  and transport, and when the report ran. */
function SpecLines({ spec }: { spec: WorkerSpecSummary | null | undefined }) {
  if (spec === undefined)
    return <p className="m-0 text-xs text-text-muted">Spec details: not reported by this server.</p>;
  if (spec === null)
    return (
      <p className="m-0 text-xs text-text-muted">
        Spec details: no source in this collection holds a qualification report of this digest yet.
      </p>
    );
  const transport = Object.hasOwn(TRANSPORT_WORDS, spec.transport) ? TRANSPORT_WORDS[spec.transport] : spec.transport;
  return (
    <div className="space-y-0.5 text-xs">
      <p className="m-0">Computed ceiling: {spec.ceiling}</p>
      <ul aria-label="Data sets" className="m-0 list-none space-y-0.5 p-0">
        {spec.data_sets.map((set) => (
          <li key={set.name}>
            {set.name}: {set.ceiling} (words: {wordLabels(set.declared_words).join(", ") || "none"})
          </li>
        ))}
      </ul>
      <p className="m-0 text-text-muted">
        {spec.api_version ? `API version ${spec.api_version} over ${transport}` : `Over ${transport}`}
      </p>
      {spec.qualified_at && <p className="m-0 text-text-muted">Qualified {listTimeTitle(spec.qualified_at)}</p>}
    </div>
  );
}

/** Under a profile, for the source the dialog was opened for: the profile it is assigned,
 *  or Qualify as a revision of it, which records the request and hands the digest to the
 *  source's Contract section to wait for the report. A refusal or a server that ignored
 *  the digest shows here, and nothing waits. */
function RevisionRequest({
  org,
  namespace,
  row,
  source,
}: {
  org: string;
  namespace: string;
  row: WorkerProfileChoice;
  source: ForSource;
}) {
  const mounted = useMounted();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<{ words: string; notApplied: boolean } | null>(null);
  if (row.profile_digest === source.assignedDigest) return <p className="m-0 text-xs">Assigned to {source.name}</p>;
  const ask = async () => {
    setBusy(true);
    setFailure(null);
    try {
      const out = await requestQualification({ org, namespace }, source.name, row.profile_digest);
      requireApplied("knowledge.source.sync_now", out, ["qualify", "profile_digest"]);
    } catch (e) {
      if (!mounted.current) return;
      setBusy(false);
      setFailure({ words: refusalLine(e), notApplied: e instanceof NotAppliedError });
      return;
    }
    if (mounted.current) source.onRequested(row.profile_digest);
  };
  return (
    <div className="space-y-1 text-xs">
      <Button type="secondary" htmlType="button" loading={busy} disabled={busy} onClick={ask}>
        Qualify as a revision of {source.name}
      </Button>
      {failure && (
        <p role="alert" className={`m-0 ${failure.notApplied ? "text-warn" : "text-danger"}`}>
          {failure.words}
        </p>
      )}
    </div>
  );
}
