import { useEffect, useId, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Table } from "@clickhouse/click-ui/Table";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import {
  decideProposals,
  getMemoryById,
  memoryHistory,
  listProposals,
  type MemoryProposal,
  type MemoryHistoryEntry,
} from "../../api";
import { setViewParam, urlParam, useIdentity, useStore } from "../../lib/state";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { callReason } from "../../lib/callReason";
import { useAbortableEffect } from "../../lib/hooks";
import { useRowNav } from "../../lib/useRowNav";
import { actorKind, actorName } from "../../lib/tasks";
import { toast, toastError } from "../../components/Toast";
import { AgentBadge, NameBadge } from "../../components/AgentBadge";
import { Alert } from "../../components/ui/Alert";
import { Chip } from "../../components/ui/Chip";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { MetaList, MetaRow } from "../../components/ui/Meta";
import { Unavailable } from "../../components/ui/Unavailable";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { TableSkeleton } from "../../components/Skeleton";

const HEADERS = [
  { label: "Fact" },
  { label: "Agent", width: "160px" },
  { label: "Proposed by", width: "150px" },
  { label: "Graded runs", width: "200px" },
  { label: "Written", width: "110px" },
];

const SHARED_KEY =
  "More than one proposal holds this key; a decision names only the key, so it cannot choose between them.";

// The server keeps at most this much of a rejection's reason.
const REASON_MAX = 512;

const ADVICE_TEXT = { accept: "Ready to accept", reject: "Suggest rejecting" } as const;

/** The proposal under review, the complete row once it is read, and why it cannot be shown. */
interface Review {
  proposal: MemoryProposal;
  row?: MemoryHistoryEntry;
  error?: string;
}

/** Facts on trial (written with `proposed=true`) and how the runs that relied on each
 *  went: a row's key opens its review, which accepts it to serve it by default or rejects
 *  it to retire it. The address names the proposal under review (`?key=`). */
export function ProposalsPanel() {
  const identity = useIdentity();
  const scope = { org: identity.org, namespace: identity.namespace };
  const [rows, setRows] = useState<MemoryProposal[] | null>(null);
  const [total, setTotal] = useState(0);
  const panel = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);
  const [review, setReview] = useState<Review | null>(null);
  // The key under review as of the latest render, for a read that answers after it opened.
  const reviewKey = useRef<string | null>(null);
  reviewKey.current = review?.proposal.memory_key ?? null;
  const [reason, setReason] = useState("");
  // What a key in the address opened instead of a review.
  const [notice, setNotice] = useState<string | null>(null);
  const reasonHint = useId();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  // Accept and Reject stay in view for a role that cannot decide, with the role it needs.
  const decideReason = callReason("memory.proposal_decide", roleRead, whoami, identity.namespace);

  const acceptReason =
    decideReason ??
    (!whoami?.authenticated || !whoami.subject || whoami.is_service_account !== false
      ? "Acceptance needs an authenticated human administrator."
      : null);

  // Closing a review returns the focus to the row's key (the Modal's opener); after a
  // decision, or with no row behind it (the address opened it), the panel takes it.
  const focusPanel = useRef(false);

  const openReview = async (proposal: MemoryProposal, fromAddress = false) => {
    focusPanel.current = fromAddress;
    setNotice(null);
    setReason("");
    setReview({ proposal });
    setViewParam("key", proposal.memory_key);
    try {
      const head = await getMemoryById(scope.org, proposal.memory_id, { omit_high_value: true });
      // History serves the complete value and approval hash, not the read precondition token.
      // The identity scopes history even on a build that ignores memory_id.
      const { rows } =
        head.found &&
        head.memory_id === proposal.memory_id &&
        head.namespace === scope.namespace &&
        head.memory_key === proposal.memory_key &&
        head.agent
          ? await memoryHistory(
              { ...scope, agent: head.agent, user_id: head.user_id || "-", session_id: head.session_id || "-" },
              proposal.memory_key,
              1,
              proposal.memory_id,
            )
          : { rows: [] };
      const row = rows.find((r) => r.memory_id === proposal.memory_id);
      setReview((current) =>
        current?.proposal === proposal
          ? {
              proposal,
              row,
              error:
                !row ||
                row.memory_id !== proposal.memory_id ||
                row.status !== "proposed" ||
                row.tombstoned_at ||
                row.redacted_at ||
                !row.content_sha256
                  ? "This proposal is no longer available. Refresh the list."
                  : undefined,
            }
          : current,
      );
    } catch {
      setReview((current) =>
        current?.proposal === proposal
          ? { proposal, error: "Could not read the full proposal. Close and try again." }
          : current,
      );
    }
  };
  const closeReview = () => {
    setReview(null);
    setViewParam("key", null);
  };

  // A decision holds every row until the list is read again.
  const [reading, setReading] = useState(false);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setReading(true);
      listProposals(scope, { signal })
        .then((r) => {
          if (!live()) return;
          setRows(r.proposals);
          setTotal(r.total);
        })
        .catch((e) => live() && setError(e))
        .finally(() => live() && setReading(false));
    },
    [identity.org, identity.namespace, reload],
  );

  // The key the address names, as the panel opens and as Back or Forward lands on it.
  const [linked, setLinked] = useState(() => ({ key: urlParam("key") }));
  useEffect(() => {
    const sync = () => setLinked({ key: urlParam("key") });
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, []);
  useAbortableEffect(
    (signal, live) => {
      const key = linked.key;
      if (!key) {
        // The address names no proposal, so none stays open over it.
        setNotice(null);
        setReview(null);
        return;
      }
      // A row opened or closed while this read is out rewrites the address. The answer for a
      // key the address does not name, or whose review is already open, changes nothing.
      const wanted = () => live() && urlParam("key") === key && reviewKey.current !== key;
      // One read beside the list's: the proposal may wait past the rows the list shows.
      listProposals(scope, { keys: [key], signal })
        .then((r) => {
          if (!wanted()) return;
          // Matched by key here: a server a release behind answers its whole list.
          const matches = r.proposals.filter((p) => p.memory_key === key);
          if (matches.length === 1) return void openReview(matches[0], true);
          setReview(null);
          setNotice(
            matches.length > 1
              ? `${matches.length} pending proposals hold this key, so this link opens none of them.`
              : r.ignored_args?.includes("memory_keys") && r.total > r.proposals.length
                ? `This proposal is not among the newest ${r.proposals.length} listed.`
                : "No pending proposal has this key.",
          );
        })
        // The address keeps the key, so a reload asks again.
        .catch((e) => wanted() && toastError("Couldn't open the proposal", e, { read: true }));
    },
    [identity.org, identity.namespace, linked],
  );

  const decide = async (decision: "accept" | "reject") => {
    if (!review?.row?.content_sha256) return;
    const key = review.proposal.memory_key;
    // The hash served with the text on screen goes with either decision.
    const read = { [key]: review.row.content_sha256 };
    setBusy(true);
    try {
      const r = await decideProposals(scope, [key], decision, read, reason.trim());
      const result = r.results[0];
      // The sidebar reads its counts again now, not at its next minute.
      useStore.setState((s) => ({ reviewDecisions: s.reviewDecisions + 1 }));
      if (r.decided === 0)
        // Not a proposal any more: rejected by the policy, or decided by someone else first.
        toast(`Not decided: ${result?.reason || "it is no longer a proposal"}`, "info");
      else if (result?.status === "conflicted")
        toast("Accepted; it contradicts another fact, so it waits in Conflicts", "ok");
      else toast(decision === "accept" ? "Accepted" : "Rejected", "ok");
    } catch (e) {
      toastError("Decision failed", e);
      // No answer, so nothing is known to be decided: the review stays open with its text
      // and the typed reason, for another try.
      return;
    } finally {
      setBusy(false);
    }
    focusPanel.current = true;
    closeReview();
    // The decided row unmounts; focus goes to the panel, and the list is read again.
    setReading(true);
    panel.current?.focus();
    setReload((n) => n + 1);
  };
  const held = busy || reading;
  // memory.proposal_decide names a proposal by key and decides the newest row of it, so a
  // key more than one proposal holds cannot be decided for one of them.
  const perKey = new Map<string, number>();
  for (const p of rows ?? []) perKey.set(p.memory_key, (perKey.get(p.memory_key) ?? 0) + 1);
  const shared = review !== null && (perKey.get(review.proposal.memory_key) ?? 0) > 1 ? SHARED_KEY : null;
  const rejectReason = decideReason ?? shared;
  const unread = !review?.row || !!review.error;
  // The rows are one tab stop; the review over them owns the keys while it is open.
  const rowNav = useRowNav({ enabled: review === null && (rows?.length ?? 0) > 0 });

  // One wrapper in every state, so the focus a decision gives it survives an empty answer.
  return (
    <div ref={panel} tabIndex={-1} className="outline-none">
      <Modal
        open={review !== null}
        onOpenChange={(open) => !open && !busy && closeReview()}
        title="Review proposal"
        description="Read the complete fact before deciding."
        className="w-full max-w-[720px]"
        // The reviewer starts at the facts and the text, not in the reason field.
        initialFocus="dialog"
        onCloseAutoFocus={(e) => {
          if (!focusPanel.current) return;
          focusPanel.current = false;
          e.preventDefault();
          panel.current?.focus();
        }}
      >
        {review && <ProposalFacts proposal={review.proposal} reader={whoami?.subject ?? ""} />}
        {review?.error ? (
          <p role="alert">{review.error}</p>
        ) : !review?.row ? (
          <p role="status">Loading full proposal…</p>
        ) : (
          <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap break-words text-sm">
            {typeof review.row.value === "string" ? review.row.value : JSON.stringify(review.row.value, null, 2)}
          </pre>
        )}
        <div className="mt-4">
          <TextAreaField
            label="Reason for rejecting"
            value={reason}
            onChange={setReason}
            disabled={busy || rejectReason !== null}
            maxLength={REASON_MAX}
            rows={2}
            aria-describedby={reasonHint}
          />
          <p id={reasonHint} className="m-0 mt-1 text-xs text-text-muted">
            Optional. Kept on the rejected fact. A rejection cannot be undone: the fact has to be proposed again.
          </p>
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={closeReview}>
            Cancel
          </Button>
          <Unavailable reason={rejectReason}>
            <Button type="danger" htmlType="button" disabled={busy || unread} onClick={() => void decide("reject")}>
              Reject
            </Button>
          </Unavailable>
          <Unavailable reason={acceptReason ?? shared}>
            <Button htmlType="button" disabled={busy || unread} onClick={() => void decide("accept")}>
              Accept reviewed fact
            </Button>
          </Unavailable>
        </ModalFooter>
      </Modal>
      {notice && (
        <Alert
          role="status"
          state="info"
          text={notice}
          className="mb-3"
          dismissible
          onDismiss={() => {
            setNotice(null);
            setViewParam("key", null);
            // The button pressed leaves with the notice.
            panel.current?.focus();
          }}
        />
      )}
      {error ? (
        <ListState kind="error" things="proposals" error={error} onRetry={() => setReload((n) => n + 1)} />
      ) : rows?.length === 0 ? (
        <ListState
          kind="empty"
          icon="check-in-circle"
          title="No proposals"
          description="A fact an agent writes as proposed waits here until it is accepted or rejected."
        />
      ) : (
        <div ref={rowNav}>
          <Table
            aria-label="Proposals"
            aria-busy={rows === null || reading || undefined}
            noDataMessage={rows === null ? <TableSkeleton label="Loading proposals" /> : undefined}
            size="sm"
            headers={HEADERS}
            rows={(rows ?? []).map((p) => ({
              id: p.memory_id,
              items: [
                {
                  label: (
                    <div className="min-w-0">
                      <Link
                        component="button"
                        type="button"
                        data-row-open=""
                        size="sm"
                        weight="mono"
                        className="min-w-0 max-w-full truncate text-left"
                        // Held while a decision or a read is out: the row may be leaving.
                        aria-disabled={held || undefined}
                        onClick={() => !held && void openReview(p)}
                      >
                        {p.memory_key}
                      </Link>
                      {p.sensitivity === "high" ? (
                        <Badge text="sensitive" state="neutral" size="sm" />
                      ) : (
                        <div className="text-sm line-clamp-2">{p.value_preview}</div>
                      )}
                      {hasAdvice(p) && <ProposalAdvice proposal={p} className="mt-1" />}
                    </div>
                  ),
                  overflowMode: "wrap",
                },
                { label: <AgentBadge agent={p.agent} /> },
                { label: p.actor ? <NameBadge name={actorName(p.actor)} quiet /> : null },
                {
                  label: (
                    <span className="tabular">
                      {p.graded_passes} passed · {p.graded_fails} failed
                    </span>
                  ),
                },
                { label: <ListTime time={p.created_at} quiet /> },
              ],
            }))}
          />
          {rows !== null && total > rows.length && (
            <p className="mt-2 text-xs text-text-muted">
              The newest {rows.length} proposals are listed; decide some to see the rest.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

/** Whether the server sent advice on `proposal`: a server a release behind sends none, and
 *  nothing stands in for it. */
function hasAdvice(proposal: MemoryProposal): boolean {
  return !!proposal.advice || (proposal.advice_reasons ?? []).length > 0;
}

/** The advice on a proposal and the reasons for it, in the server's order and words: an
 *  unknown code shows its title like any other. */
function ProposalAdvice({ proposal, className = "" }: { proposal: MemoryProposal; className?: string }) {
  return (
    <span className={`flex flex-wrap items-center gap-1.5 ${className}`}>
      {proposal.advice && <Badge text={ADVICE_TEXT[proposal.advice]} state="info" size="sm" />}
      {(proposal.advice_reasons ?? []).map((r) => (
        <Chip key={r.code} label={r.title} />
      ))}
    </span>
  );
}

/** What the reviewer weighs before the text: the key a decision names, who proposed it,
 *  through which agent, since when, how the graded runs that used its key went, and the
 *  advice on it. */
function ProposalFacts({ proposal, reader }: { proposal: MemoryProposal; reader: string }) {
  const actor = proposal.actor ?? "";
  // A hint only: the server knows the reviewer's linked identities and decides.
  const own = reader !== "" && actor.replace(/^(human|process):/, "").toLowerCase() === reader.toLowerCase();
  const graded = proposal.graded_passes + proposal.graded_fails > 0;
  return (
    <MetaList className="mb-4">
      <MetaRow label="Key" mono>
        {proposal.memory_key}
      </MetaRow>
      {actor && (
        <MetaRow label="Proposed by">
          <span className="inline-flex flex-wrap items-center gap-1.5">
            <NameBadge name={actorName(actor)} />
            {actorKind(actor) === "human" ? "a person" : "an agent"}
          </span>
          {own && <span className="block">You proposed this, so another administrator accepts it.</span>}
        </MetaRow>
      )}
      <MetaRow label="Agent">
        <AgentBadge agent={proposal.agent} />
      </MetaRow>
      <MetaRow label="First proposed">
        <ListTime time={proposal.created_at} />
      </MetaRow>
      <MetaRow label="Graded runs">
        {graded ? (
          <>
            {proposal.graded_passes} passed · {proposal.graded_fails} failed
            <span className="block text-text-muted">Graded runs relied on this key, not on this exact text.</span>
          </>
        ) : (
          "No graded run has used this key."
        )}
      </MetaRow>
      {hasAdvice(proposal) && (
        <MetaRow label="Advice">
          <ProposalAdvice proposal={proposal} />
        </MetaRow>
      )}
    </MetaList>
  );
}
