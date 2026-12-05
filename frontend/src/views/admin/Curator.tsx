import { useId, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { ProgressBar } from "@clickhouse/click-ui/ProgressBar";
import { Table } from "@clickhouse/click-ui/Table";
import {
  curatorStatus,
  type CuratorFindings,
  type CuratorPrimer,
  type CuratorProposals,
  type CuratorStatus,
} from "../../api/curator";
import { Loading, Panel, SectionHeading, Stat } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { fmtInt } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { useIdentity, useStore } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";
import { useRowNav } from "../../lib/useRowNav";

/** Why a section lists nothing, by the server's code. */
const UNAVAILABLE: Record<string, string> = {
  too_large: "Too many rows to list here",
  no_usage_labels: "No usage labels in this namespace yet",
};
/** A code this build has no words for still says the section is not listed. */
const reasonOf = (code: string) => UNAVAILABLE[code] ?? "Not available";

const HEADERS = [{ label: "Fact" }, { label: "Why it is listed" }, { label: "Count", width: "90px" }];

const days = (n: number) => (n === 0 ? "Under a day" : n === 1 ? "1 day" : `${fmtInt(n)} days`);

/** One section of the report: a titled card, named by its heading. */
function Card({ title, actions, children }: { title: string; actions?: ReactNode; children: ReactNode }) {
  const id = useId();
  return (
    <Panel as="section" aria-labelledby={id}>
      <SectionHeading label={title} level={2} id={id} actions={actions} />
      {children}
    </Panel>
  );
}

const Line = ({ children }: { children: ReactNode }) => <p className="m-0 text-sm text-text-muted">{children}</p>;

/** The proposal queue in counts, with the way to the tab that decides them. */
function ProposalsCard({ proposals }: { proposals: CuratorProposals }) {
  const navigate = useStore((s) => s.navigate);
  return (
    <Card
      title="Proposals"
      actions={
        <Link
          component="button"
          type="button"
          size="sm"
          onClick={() => navigate("admin:review_queue", { query: { tab: "proposals" } })}
        >
          Open Proposals
        </Link>
      }
    >
      {proposals.unavailable ? (
        <Line>{reasonOf(proposals.unavailable)}</Line>
      ) : (
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Stat label="Pending" value={fmtInt(proposals.pending)} />
          <Stat label="Oldest waiting" value={proposals.pending > 0 ? days(proposals.oldest_days) : "—"} />
          <Stat label="Filed in 7 days" value={fmtInt(proposals.filed_7d)} />
          <Stat label="Decided in 7 days" value={fmtInt(proposals.decided_7d)} />
        </div>
      )}
    </Card>
  );
}

/** What is spent of one startup budget. */
function Meter({ label, text, used, budget }: { label: string; text: string; used: number; budget: number }) {
  const pct = budget > 0 ? Math.min(100, Math.round((used / budget) * 100)) : 0;
  return (
    <div>
      <div className="mb-1 flex flex-wrap items-baseline justify-between gap-x-3 text-sm">
        <span>{label}</span>
        <span className="tabular-nums text-text-muted">{text}</span>
      </div>
      {/* Click UI's ProgressBar sets no role or value, so the meter's ARIA is passed in.
          Past the budget the bar stays full and the text says by how much. */}
      <ProgressBar
        type="small"
        progress={pct}
        role="meter"
        aria-label={label}
        aria-valuenow={pct}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuetext={text}
      />
    </div>
  );
}

/** The guide and the pinned facts, each against the startup budget it spends. */
function PrimerCard({ primer }: { primer: CuratorPrimer }) {
  const tokens = (used: number, budget: number) => `${fmtInt(used)} of ${fmtInt(budget)} tokens`;
  const facts = `${fmtInt(primer.pinned)} ${primer.pinned === 1 ? "fact" : "facts"}`;
  return (
    <Card title="Startup budget">
      <div className="space-y-3">
        {primer.over && <Badge text="Over budget" state="warning" size="sm" />}
        <Meter
          label="Guide"
          text={tokens(primer.guide_tokens, primer.guide_budget_tokens)}
          used={primer.guide_tokens}
          budget={primer.guide_budget_tokens}
        />
        {primer.unavailable ? (
          <div className="text-sm">
            <div className="mb-1">Pinned facts</div>
            <Line>{reasonOf(primer.unavailable)}</Line>
          </div>
        ) : (
          <Meter
            label="Pinned facts"
            text={`${facts}, ${tokens(primer.pinned_tokens, primer.pinned_budget_tokens)}`}
            used={primer.pinned_tokens}
            budget={primer.pinned_budget_tokens}
          />
        )}
      </div>
    </Card>
  );
}

/** One list of findings: each fact's key, which opens it, why it is listed in the server's
 *  words, and what the reason counts. A section the answer does not hold draws nothing. */
function FindingsCard({
  title,
  section,
  onOpen,
}: {
  title: string;
  section: CuratorFindings | null | undefined;
  onOpen: (key: string) => void;
}) {
  if (!section) return null;
  return (
    <Card title={title}>
      {section.unavailable ? (
        <Line>{reasonOf(section.unavailable)}</Line>
      ) : section.items.length === 0 ? (
        <Line>Nothing to do</Line>
      ) : (
        <Table
          aria-label={title}
          size="sm"
          headers={HEADERS}
          rows={section.items.map((f) => ({
            // A fact can be listed under more than one reason.
            id: `${f.memory_id}/${f.code}`,
            items: [
              {
                label: (
                  <Link
                    component="button"
                    type="button"
                    data-row-open=""
                    size="sm"
                    weight="mono"
                    className="min-w-0 max-w-full truncate text-left"
                    onClick={() => onOpen(f.memory_key)}
                  >
                    {f.memory_key}
                  </Link>
                ),
              },
              {
                label: (
                  <div className="min-w-0">
                    <div>{f.title}</div>
                    {f.ref && <div className="break-all font-mono text-xs text-text-muted">{f.ref}</div>}
                  </div>
                ),
                overflowMode: "wrap",
              },
              {
                label:
                  f.count > 0 ? (
                    <span className="tabular-nums">{fmtInt(f.count)}</span>
                  ) : (
                    <span className="text-text-muted">—</span>
                  ),
              },
            ],
          }))}
        />
      )}
    </Card>
  );
}

/**
 * Curator: what in the namespace needs a person, one card per section of the report: the
 * proposal queue in counts, the facts that need a second look, the facts out of date, the
 * startup budget, and the facts to pin or unpin. A finding's key opens the fact in the
 * memory drawer, where it is edited, pinned or unpinned; the panel writes nothing.
 *
 * It reads once when it opens, for a role that reaches the report. Any other role sees what
 * it needs and nothing is read. A deployment that does not serve the report says so in one
 * line.
 */
export function CuratorPanel() {
  const identity = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  const reason = useOpReason("curator.status", identity.namespace);
  const [status, setStatus] = useState<CuratorStatus | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  // Every finding on the panel is one row list, so the keys are one tab stop (lib/useRowNav).
  const nav = useRowNav({ enabled: !inspectedMemoryKey && status !== null });

  useAbortableEffect(
    (signal, live) => {
      // What is held may be another role's answer, or a failed read's.
      setStatus(null);
      setError(null);
      if (reason) return;
      curatorStatus({ org: identity.org, namespace: identity.namespace }, { signal })
        .then((r) => live() && setStatus(r))
        .catch((e: unknown) => live() && setError(e));
    },
    [identity.org, identity.namespace, reload, reason],
  );

  if (reason) return <Line>{reason}</Line>;
  if (error)
    return isOpAbsent(error) ? (
      <Line>The curator's findings are not available on this deployment yet.</Line>
    ) : (
      <ListState kind="error" things="the curator's findings" error={error} onRetry={() => setReload((n) => n + 1)} />
    );
  if (status === null) return <Loading label="Loading the curator's findings" />;
  // The fact opens by its key, whichever agent holds it.
  const open = (key: string) => inspect(key, { agent: "*" });
  return (
    <div ref={nav} className="space-y-4">
      {status.proposals && <ProposalsCard proposals={status.proposals} />}
      <FindingsCard title="Needs a second look" section={status.flagged} onOpen={open} />
      <FindingsCard title="Out of date" section={status.stale} onOpen={open} />
      {status.primer && <PrimerCard primer={status.primer} />}
      <FindingsCard title="Worth pinning" section={status.pin} onOpen={open} />
      <FindingsCard title="Pins to remove" section={status.unpin} onOpen={open} />
    </div>
  );
}
