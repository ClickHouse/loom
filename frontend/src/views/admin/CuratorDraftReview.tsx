import { useId, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import type { LearningEntry } from "../../api";
import type { CuratorDraft, CuratorDraftEvidence } from "../../api/curator";
import { Alert, Panel, Unavailable } from "../../components/ui";
import { ListTime } from "../../components/ui/ListTime";
import { formatValue } from "../../lib/format";

/** What the row and the review say of a draft whose question left the namespace's gaps. */
const NO_QUESTION = "The question is no longer kept";
/** Why Accept is unavailable when the two reads of the draft hold different text. */
export const DRAFT_CHANGED = "The draft changed since its evidence was read. Close and open it again.";
/** Why Reject is unavailable until a reason is given. */
export const DRAFT_REJECT_NEEDS_REASON = "Give a reason for rejecting a curator draft.";
/** Why a draft drawn without its review cannot be accepted: the acceptance names the text
 *  a reviewer read beside its evidence, and the report that holds the evidence is not here. */
export const DRAFT_NOT_READ = "The evidence of this curator draft has not been read, so it cannot be accepted here.";
/** The server's refusal of a reviewer who is no person signed in under their own name. */
export const DRAFT_NEEDS_PERSON = "A human administrator must review the draft.";

/** The passage as plain text with each quoted span marked. The spans count code points, in
 *  order and apart; one that does not fit the passage is left unmarked. Nothing in the
 *  passage is drawn as markup or as a link. */
export function Passage({ passage, spans }: { passage: string; spans: number[][] }) {
  const points = Array.from(passage);
  const parts: ReactNode[] = [];
  let at = 0;
  for (const [start, end] of spans) {
    if (!(at <= start && start < end && end <= points.length)) continue;
    parts.push(points.slice(at, start).join(""));
    parts.push(
      <mark key={start} className="bg-accent/15 text-text font-medium">
        {points.slice(start, end).join("")}
      </mark>,
    );
    at = end;
  }
  parts.push(points.slice(at).join(""));
  return (
    <p className="m-0 border-l-2 border-border pl-2 text-sm text-text-muted whitespace-pre-wrap break-words">{parts}</p>
  );
}

/** What the quote check found of the draft's quotes: the passage with the quotes marked, or
 *  why there is none to show. */
function Evidence({ evidence }: { evidence: CuratorDraftEvidence }) {
  if (evidence.verdict === "found")
    return (
      <div>
        <div className="mb-1 text-xs font-medium text-text-muted">Quote found in the document</div>
        <Passage passage={evidence.passage ?? ""} spans={evidence.quote_spans ?? []} />
        <p className="m-0 mt-1 text-xs text-text-muted">
          The check compares words: it does not say whether they support the answer.
        </p>
      </div>
    );
  if (evidence.verdict === "not_in_cited_revision" || evidence.reason === "missing")
    return (
      <Alert
        role="status"
        state="danger"
        text={
          <>
            <strong>The evidence is gone.</strong> The quoted text is no longer in the document this draft cites. Reject
            the draft.
          </>
        }
      />
    );
  if (evidence.reason === "superseded")
    return (
      <Alert
        role="status"
        state="warning"
        text={
          <>
            <strong>The document changed since the draft.</strong> The quotes were read from an earlier text, so they
            could not be checked against the document as it is now.
          </>
        }
      />
    );
  return (
    <Alert
      role="status"
      state="warning"
      text={
        <>
          <strong>The evidence could not be checked.</strong>{" "}
          {evidence.reason ? `Reason: ${evidence.reason}` : "The check gave no reason."}
        </>
      }
    />
  );
}

/** One labelled part of the review. */
function Part({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <div className="mb-1 text-xs font-medium text-text-muted">{label}</div>
      {children}
    </div>
  );
}

/**
 * A curator's drafted answer in the Learnings list. The row keeps the draft's key as its
 * opener, with the question under it. Opened, the review shows the question, the drafted
 * answer, the passage it quotes with each quote marked, and the document, its revision and
 * who wrote it, all as plain text. Accept sends the hash of the text the list served, and is
 * unavailable when the evidence was read for other text. Reject needs a reason.
 */
export function CuratorDraftPanel({
  entry,
  draft,
  open,
  onToggle,
  reason,
  onReason,
  reviewReason,
  personReason,
  onDecide,
}: {
  entry: LearningEntry;
  draft: CuratorDraft;
  open: boolean;
  onToggle: () => void;
  reason: string;
  onReason: (value: string) => void;
  /** Why the caller's role cannot decide, or null. */
  reviewReason: string | null;
  /** Why the caller cannot accept as a person, or null. */
  personReason: string | null;
  onDecide: (decision: "promote" | "reject") => void;
}) {
  const region = useId();
  const hint = useId();
  const question = draft.question_state === "expired" || !draft.question ? NO_QUESTION : draft.question;
  const changed = entry.content_sha256 !== draft.content_sha256;
  const acceptReason = reviewReason ?? personReason ?? (changed ? DRAFT_CHANGED : null);
  const rejectReason = reviewReason ?? (reason.trim() ? null : DRAFT_REJECT_NEEDS_REASON);
  return (
    <Panel>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <span className="flex min-w-0 flex-wrap items-center gap-2">
          <Link
            component="button"
            type="button"
            size="sm"
            weight="mono"
            className="min-w-0 max-w-full break-all text-left"
            aria-expanded={open}
            aria-controls={region}
            onClick={onToggle}
          >
            {entry.memory_key}
          </Link>
          <Badge text="Curator draft" state="info" size="sm" />
        </span>
        <span className="text-xs text-text-muted tabular">
          <ListTime time={entry.proposed_at} quiet />
        </span>
      </div>
      <div className="mt-1 text-xs text-text-muted break-words">{question}</div>
      {open && (
        <div id={region} className="mt-3 space-y-3">
          <Part label="Question">
            <div className="text-sm break-words">{question}</div>
          </Part>
          <Part label="Drafted answer">
            <div className="text-sm text-text whitespace-pre-wrap break-words">{formatValue(entry.proposed_value)}</div>
          </Part>
          <Evidence evidence={draft.evidence} />
          <Part label="Document">
            <div className="text-sm break-all font-mono">{draft.source_uri || "No document is cited"}</div>
            <div className="text-xs text-text-muted">
              Revision {draft.revision ?? 0}
              {draft.source_actor && (
                <>
                  {" · written by "}
                  {draft.source_actor}
                  {draft.source_class && ` (${draft.source_class})`}
                </>
              )}
              {draft.source_ingested_at && (
                <>
                  {" · "}
                  <ListTime time={draft.source_ingested_at} />
                </>
              )}
            </div>
          </Part>
          <div>
            <TextAreaField
              label="Reason for the decision"
              value={reason}
              onChange={onReason}
              rows={2}
              aria-describedby={hint}
            />
            <p id={hint} className="m-0 mt-1 text-xs text-text-muted">
              Required to reject a curator draft. Recorded in the audit trail.
            </p>
            <p className="m-0 text-xs text-text-muted">A rejection cannot be undone.</p>
          </div>
          <div className="flex items-center justify-end gap-2">
            <Unavailable reason={rejectReason}>
              <Button type="secondary" htmlType="button" iconLeft="cross" onClick={() => onDecide("reject")}>
                Reject
              </Button>
            </Unavailable>
            <Unavailable reason={acceptReason}>
              <Button type="secondary" htmlType="button" iconLeft="check" onClick={() => onDecide("promote")}>
                Accept
              </Button>
            </Unavailable>
          </div>
        </div>
      )}
    </Panel>
  );
}
