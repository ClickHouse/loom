import { useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import {
  decideProposals,
  getMemoryById,
  memoryHistory,
  listProposals,
  type MemoryProposal,
  type MemoryHistoryEntry,
} from "../../api";
import { useIdentity, useStore } from "../../lib/state";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { callReason } from "../../lib/callReason";
import { useAbortableEffect } from "../../lib/hooks";
import { toast, toastError } from "../../components/Toast";
import { AgentBadge } from "../../components/AgentBadge";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { RowMenu } from "../../components/ui/RowMenu";
import { Unavailable } from "../../components/ui/Unavailable";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { TableSkeleton } from "../../components/Skeleton";

const HEADERS = [
  { label: "Fact" },
  { label: "Agent", width: "160px" },
  { label: "Graded runs", width: "200px" },
  { label: "Written", width: "110px" },
  { label: <span className="sr-only">Decision</span>, width: "150px" },
];

const SHARED_KEY =
  "More than one proposal holds this key; a decision names only the key, so it cannot choose between them.";

/** Facts on trial (written with `proposed=true`) and how the runs that relied on each
 *  went: accept one to serve it by default, reject it to retire it. */
export function ProposalsPanel() {
  const identity = useIdentity();
  const scope = { org: identity.org, namespace: identity.namespace };
  const [rows, setRows] = useState<MemoryProposal[] | null>(null);
  const [total, setTotal] = useState(0);
  const panel = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);
  const [review, setReview] = useState<{ proposal: MemoryProposal; row?: MemoryHistoryEntry; error?: string } | null>(
    null,
  );
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  // Accept and Reject stay in view for a role that cannot decide, with the role it needs.
  const decideReason = callReason("memory.proposal_decide", roleRead, whoami, identity.namespace);

  const acceptReason =
    decideReason ??
    (!whoami?.authenticated || !whoami.subject || whoami.is_service_account !== false
      ? "Acceptance needs an authenticated human administrator."
      : null);

  const openReview = async (proposal: MemoryProposal) => {
    setReview({ proposal });
    try {
      const head = await getMemoryById(scope.org, proposal.memory_id, { omit_high_value: true });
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

  const decide = async (key: string, decision: "accept" | "reject", approvedHash = "") => {
    setBusy(true);
    try {
      const r = await decideProposals(scope, [key], decision, {
        [key]: approvedHash,
      });
      const result = r.results[0];
      // The sidebar reads its counts again now, not at its next minute.
      useStore.setState((s) => ({ reviewDecisions: s.reviewDecisions + 1 }));
      if (r.decided === 0)
        // Not a proposal any more: decided by the policy or by someone else first.
        toast(`Not decided: ${result.reason || "it is no longer a proposal"}`, "info");
      else if (result.status === "conflicted")
        toast("Accepted; it contradicts another fact, so it waits in Conflicts", "ok");
      else toast(decision === "accept" ? "Accepted" : "Rejected", "ok");
    } catch (e) {
      toastError("Decision failed", e);
    } finally {
      setBusy(false);
      setReview(null);
    }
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

  // One wrapper in every state, so the focus a decision gives it survives an empty answer.
  return (
    <div ref={panel} tabIndex={-1} className="outline-none">
      <Modal
        open={review !== null}
        onOpenChange={(open) => !open && !busy && setReview(null)}
        title="Review proposal"
        description="Read the complete fact before accepting it."
        className="w-full max-w-[720px]"
      >
        {review?.error ? (
          <p role="alert">{review.error}</p>
        ) : !review?.row ? (
          <p role="status">Loading full proposal…</p>
        ) : (
          <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap break-words text-sm">
            {typeof review.row.value === "string" ? review.row.value : JSON.stringify(review.row.value, null, 2)}
          </pre>
        )}
        <ModalFooter>
          <Button type="secondary" disabled={busy} onClick={() => setReview(null)}>
            Cancel
          </Button>
          <Unavailable reason={acceptReason}>
            <Button
              disabled={busy || !review?.row || !!review.error}
              onClick={() =>
                review?.row && void decide(review.proposal.memory_key, "accept", review.row.content_sha256)
              }
            >
              Accept reviewed fact
            </Button>
          </Unavailable>
        </ModalFooter>
      </Modal>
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
        <>
          <Table
            aria-label="Proposals"
            aria-busy={rows === null || reading || undefined}
            noDataMessage={rows === null ? <TableSkeleton label="Loading proposals" /> : undefined}
            size="sm"
            headers={HEADERS}
            rows={(rows ?? []).map((p) => {
              const lone = perKey.get(p.memory_key) === 1;
              return {
                id: p.memory_id,
                items: [
                  {
                    label: (
                      <div className="min-w-0">
                        <div className="font-mono text-xs">{p.memory_key}</div>
                        {p.sensitivity === "high" ? (
                          <Badge text="sensitive" state="neutral" size="sm" />
                        ) : (
                          <div className="text-sm line-clamp-2">{p.value_preview}</div>
                        )}
                      </div>
                    ),
                    overflowMode: "wrap",
                  },
                  { label: <AgentBadge agent={p.agent} /> },
                  {
                    label: (
                      <span className="inline-flex items-center gap-1.5 tabular">
                        {p.graded_passes} passed · {p.graded_fails} failed
                        {p.ready && <Badge text={`ready to ${p.ready}`} state="info" size="sm" />}
                      </span>
                    ),
                  },
                  { label: <ListTime time={p.created_at} quiet /> },
                  {
                    label: (
                      <span className="inline-flex items-center gap-2">
                        <Unavailable reason={acceptReason ?? (lone ? null : SHARED_KEY)}>
                          <Button
                            type="secondary"
                            htmlType="button"
                            disabled={held}
                            aria-label={`Accept ${p.memory_key}`}
                            onClick={() => void openReview(p)}
                          >
                            Accept
                          </Button>
                        </Unavailable>
                        {lone && (
                          <RowMenu
                            name={p.memory_key}
                            items={[
                              {
                                label: "Reject",
                                danger: true,
                                disabled: held,
                                reason: decideReason,
                                onSelect: () => void decide(p.memory_key, "reject"),
                              },
                            ]}
                          />
                        )}
                      </span>
                    ),
                  },
                ],
              };
            })}
          />
          {rows !== null && total > rows.length && (
            <p className="mt-2 text-xs text-text-muted">
              The newest {rows.length} proposals are listed; decide some to see the rest.
            </p>
          )}
        </>
      )}
    </div>
  );
}
