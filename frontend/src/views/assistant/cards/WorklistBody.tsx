import type { ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import type { NamespaceWorklist, WorklistItem, WorklistKind } from "../../../api";
import { AgentBadge, NameBadge } from "../../../components/AgentBadge";
import { SectionHeading } from "../../../components/ui";
import { ListTime } from "../../../components/ui/ListTime";
import { sentenceCase } from "../../../lib/format";
import { isNamespaceAdmin } from "../../../lib/role";
import { useStore } from "../../../lib/state";
import { CardKey, useCardLinked } from "./linked";
import { useCardSection } from "./section";

/**
 * The worklist card's body: what `namespace.worklist` lists as waiting for a person's
 * decision, one section per kind that holds a waiting row, in the answer's order. A row
 * names its key and its writer, and says how often its key was recalled; it never carries
 * a value. A conflict or a stale verification opens in the memory drawer under the
 * writer's identity; a proposal opens its address in the Review queue. The card settles
 * nothing: it links to where a person does.
 */

/** The kinds the card knows: its section's heading and where its rows open. A kind added
 *  later shows by its words, with rows that open nothing, until it is named here. */
const KINDS: Record<string, { label: string; opens: "drawer" | "proposal" }> = {
  conflict: { label: "Conflicts", opens: "drawer" },
  proposal: { label: "Proposals", opens: "proposal" },
  stale_verification: { label: "Stale verifications", opens: "drawer" },
};

/** A kind's wire name as words; a name of underscores alone shows as it is. */
const kindWords = (kind: string) => sentenceCase(kind.replace(/_/g, " ").trim()) || kind;

const openQueue = (query: Record<string, string>) => useStore.getState().navigate("admin:review_queue", { query });

/** `namespace` is the conversation's, which the rows were read in: the link to the admin's
 *  page shows only to an admin of it. */
export function WorklistBody({ result, namespace }: { result: NamespaceWorklist; namespace: string }) {
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const linked = useCardLinked();
  const admin = isNamespaceAdmin(whoami, mine, namespace);
  const waiting = result.kinds.filter((k) => k.total > 0);
  const period = `the last ${result.window_days} days`;
  return (
    <div className="space-y-3">
      {waiting.length === 0 ? (
        <p className="text-sm text-text-muted" role="status">
          Nothing waits for a decision in this namespace.
        </p>
      ) : (
        <>
          {!result.served_recorded && (
            <p className="text-xs text-text-muted">
              No agent read is recorded in this namespace in {period}; the order is by last write.
            </p>
          )}
          {waiting.map((k) => (
            <KindSection
              key={k.kind}
              kind={k}
              rows={result.items.filter((i) => i.kind === k.kind)}
              // With no served read recorded, a count of 0 is not the row's own.
              served={result.served_recorded ? period : null}
            />
          ))}
          <p className="text-xs text-text-muted leading-relaxed">
            Learnings, duplicates and definitions are decided in the Review queue and are not listed here.
          </p>
        </>
      )}
      {admin ? (
        linked && (
          <Link component="button" type="button" size="sm" onClick={() => openQueue({ tab: "conflicts" })}>
            Open in Review queue
          </Link>
        )
      ) : (
        <p className="text-xs text-text-muted">
          A namespace admin resolves conflicts and decides proposals in the Review queue.
        </p>
      )}
    </div>
  );
}

function KindSection({ kind: k, rows, served }: { kind: WorklistKind; rows: WorklistItem[]; served: string | null }) {
  const { prefix, level } = useCardSection();
  const known = Object.hasOwn(KINDS, k.kind) ? KINDS[k.kind] : null;
  const label = known?.label ?? kindWords(k.kind);
  const id = `${prefix}-worklist-${k.kind}`;
  return (
    <section aria-labelledby={id} className="space-y-1.5" data-kind={k.kind}>
      <SectionHeading
        id={id}
        level={level}
        label={label}
        count={k.truncated ? undefined : k.total}
        caption={k.truncated ? `${rows.length} of ${k.total} listed` : undefined}
      />
      <p className="text-xs text-text-muted">{k.reason}</p>
      <ul className="space-y-1.5" aria-label={label}>
        {rows.map((item) => (
          <Row key={item.memory_id} item={item} opens={known?.opens ?? null} served={served} />
        ))}
      </ul>
    </section>
  );
}

function Row({
  item,
  opens,
  served,
}: {
  item: WorklistItem;
  /** Where the key opens; null for a kind the card does not know. */
  opens: "drawer" | "proposal" | null;
  /** The window the served count covers, in words; null when no served read is recorded. */
  served: string | null;
}) {
  const inspect = useStore((s) => s.inspect);
  const linked = useCardLinked();
  const facts: ReactNode[] = [];
  if (served !== null)
    facts.push(
      item.served_count > 0
        ? `Recalled ${item.served_count.toLocaleString()}× by ${item.served_agents.toLocaleString()} ${
            item.served_agents === 1 ? "agent" : "agents"
          } in ${served}`
        : `No agent read in ${served}`,
    );
  if (item.used_count > 0 || item.harm_count > 0)
    facts.push(
      `used ${item.used_count.toLocaleString()}×, harm ${item.harm_count.toLocaleString()}× (this row, all time)`,
    );
  facts.push(
    <>
      last written <ListTime time={item.updated_at} />
    </>,
  );
  // Every kind's item carries who verified the row; it is this kind's reason to wait.
  if (item.kind === "stale_verification" && item.verified_by)
    facts.push(
      <>
        verified by {item.verified_by} <ListTime time={item.verified_at} />
      </>,
    );
  return (
    <li className="text-sm">
      <div className="flex flex-wrap items-center gap-x-2">
        {opens === "drawer" ? (
          // Opened under its whole writer identity: memory.get reads a row by it, and a key
          // may have a live copy under another.
          <CardKey
            memoryKey={item.memory_key}
            onInspect={(k) => inspect(k, { agent: item.agent, userId: item.user_id, sessionId: item.session_id })}
          />
        ) : opens === "proposal" && linked ? (
          <Link
            component="button"
            type="button"
            size="sm"
            className="min-h-9 max-w-full pointer-coarse:min-h-11"
            onClick={() => openQueue({ tab: "proposals", key: item.memory_key })}
            aria-label={`Open proposal ${item.memory_key} in the Review queue`}
          >
            <span className="font-mono text-xs break-all text-left">{item.memory_key}</span>
          </Link>
        ) : (
          <span className="font-mono text-xs break-all text-text">{item.memory_key}</span>
        )}
        <AgentBadge agent={item.agent} />
        {item.user_id !== "-" && <NameBadge name={`user ${item.user_id}`} />}
        {item.session_id !== "-" && <NameBadge name={`session ${item.session_id}`} />}
        {item.sensitivity === "high" && <Badge text="high sensitivity" state="neutral" size="sm" />}
      </div>
      {/* The version is a nanosecond stamp a JavaScript number cannot hold exactly: the row's
          writer tells two copies of a key apart. */}
      <p className="text-xs text-text-muted tabular">
        {facts.map((fact, i) => (
          <span key={i}>
            {i > 0 && " · "}
            {fact}
          </span>
        ))}
      </p>
    </li>
  );
}
