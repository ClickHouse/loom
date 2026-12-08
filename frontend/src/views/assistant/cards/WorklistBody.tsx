import type { ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import type { NamespaceWorklist, WorklistEntry, WorklistItem, WorklistKind, WorklistNotListed } from "../../../api";
import { AgentBadge, NameBadge } from "../../../components/AgentBadge";
import { SectionHeading } from "../../../components/ui";
import { ListTime } from "../../../components/ui/ListTime";
import { sentenceCase } from "../../../lib/format";
import { isNamespaceAdmin } from "../../../lib/role";
import { useStore } from "../../../lib/state";
import { stateLabel } from "../../../lib/stewardship";
import { type ShowMoreRows, useShowMore } from "../../../lib/useShowMore";
import { CardKey, useCardLinked } from "./linked";
import { useCardSection } from "./section";

/**
 * The worklist card's body: what `namespace.worklist` lists as waiting for a person's
 * decision, one section per kind that holds a waiting thing, in the answer's order. A
 * memory row names its key and its writer, and says how often its key was recalled; an
 * entry, which is not a memory row, names its label, its state and since when it waits.
 * Neither carries a value. A conflict or a stale verification opens in the memory drawer
 * under the writer's identity; a proposal and a review open their address in the Review
 * queue. A kind the answer did not read for the caller is one line with no number. The
 * card settles nothing: it links to where a person does.
 */

/** A kind the card knows: its section's heading, where a memory row's key opens, the
 *  Review queue query an entry opens and an entry's state in words. A kind added later
 *  shows by its words, with rows that open nothing, until it is named here. */
interface KindSpec {
  label: string;
  opens?: "drawer" | "proposal";
  address?: (entry: WorklistEntry) => Record<string, string>;
  stateWords?: (state: string) => string;
}

const KINDS: Record<string, KindSpec> = {
  conflict: { label: "Conflicts", opens: "drawer" },
  proposal: { label: "Proposals", opens: "proposal" },
  review: {
    label: "Reviews",
    // The Stewardship tab at the item. `target_agent`, not `agent`: the Runs page owns that key.
    address: (e) => ({
      tab: "stewardship",
      target_kind: e.target_kind,
      target_key: e.target_key,
      target_agent: e.agent,
    }),
    stateWords: stateLabel,
  },
  stale_verification: { label: "Stale verifications", opens: "drawer" },
};

const specOf = (kind: string): KindSpec | null => (Object.hasOwn(KINDS, kind) ? KINDS[kind] : null);

/** A wire name as words; a name of underscores alone shows as it is. */
const kindWords = (kind: string) => sentenceCase(kind.replace(/_/g, " ").trim()) || kind;

const kindLabel = (kind: string) => specOf(kind)?.label ?? kindWords(kind);

const openQueue = (query: Record<string, string>) => useStore.getState().navigate("admin:review_queue", { query });

/** The rows a kind shows before "Show the other N listed": the count the assistant's
 *  connection lists, so the card and an answer show the same head of a kind. */
const FIRST_ROWS = 5;

/** One row of a kind: a memory row, keyed by its id, or an entry, keyed by its whole
 *  address (a memory and a document can share a key). */
type KindRow = { key: string; item: WorklistItem } | { key: string; entry: WorklistEntry };

const ROWS: ShowMoreRows<KindRow> = {
  key: (row) => row.key,
  rows: (list) =>
    [...(list?.querySelectorAll<HTMLElement>("li[data-row]") ?? [])].map((li) => [
      li.dataset.row ?? "",
      li.querySelector<HTMLElement>("button") ?? li,
    ]),
};

/** An answer's list field; a missing one, or one that is not a list, is empty. */
const listOf = <T,>(value: T[] | undefined): T[] => (Array.isArray(value) ? value : []);

/** `namespace` is the conversation's, which the rows were read in: the link to the admin's
 *  page shows only to an admin of it. */
export function WorklistBody({ result, namespace }: { result: NamespaceWorklist; namespace: string }) {
  const whoami = useStore((s) => s.whoami);
  const mine = useStore((s) => s.myNamespaces);
  const linked = useCardLinked();
  const admin = isNamespaceAdmin(whoami, mine, namespace);
  const waiting = result.kinds.filter((k) => k.total > 0);
  const entries = listOf(result.entries);
  const notListed = listOf(result.not_listed);
  const period = `the last ${result.window_days} days`;
  const rowsOf = (kind: string): KindRow[] => {
    const items = result.items.filter((i) => i.kind === kind);
    if (items.length > 0) return items.map((item) => ({ key: item.memory_id, item }));
    return entries
      .filter((e) => e.kind === kind)
      .map((entry) => ({
        key: JSON.stringify([entry.kind, entry.target_kind, entry.ref, entry.agent, entry.target_key]),
        entry,
      }));
  };
  return (
    <div className="space-y-3">
      {waiting.length === 0 ? (
        <p className="text-sm text-text-muted" role="status">
          {notListed.length > 0
            ? "Nothing waits in the kinds you can list."
            : "Nothing waits for a decision in this namespace."}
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
              rows={rowsOf(k.kind)}
              // With no served read recorded, a count of 0 is not the row's own.
              served={result.served_recorded ? period : null}
            />
          ))}
        </>
      )}
      {notListed.map((k) => (
        <NotListedLine key={k.kind} kind={k} />
      ))}
      {waiting.length > 0 && (
        <p className="text-xs text-text-muted leading-relaxed">
          Learnings, duplicates and definitions are decided in the Review queue and are not listed here.
        </p>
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

/** A kind the answer did not read for the caller, with no number: nothing says whether
 *  anything of it waits. The card's Read again is the retry. */
function NotListedLine({ kind: k }: { kind: WorklistNotListed }) {
  return (
    <p className="text-xs text-text-muted" data-not-listed={k.kind}>
      {kindLabel(k.kind)}:{" "}
      {k.cause === "role" ? `not shown to your role (needs ${k.listing_role}).` : "could not be read."}
    </p>
  );
}

/** What stands beside a kind's heading: its count, or how many of it are listed. A capped
 *  kind's total is a floor. */
function countOf(k: WorklistKind, listed: number): { count?: number; caption?: string } {
  if (k.truncated) return { caption: `${listed} of ${k.capped ? "at least " : ""}${k.total} listed` };
  return k.capped ? { caption: `at least ${k.total}` } : { count: k.total };
}

function KindSection({ kind: k, rows, served }: { kind: WorklistKind; rows: KindRow[]; served: string | null }) {
  const { prefix, level } = useCardSection();
  const spec = specOf(k.kind);
  const label = kindLabel(k.kind);
  const id = `${prefix}-worklist-${k.kind}`;
  const { shown, list, moreLabel, showMore } = useShowMore(rows, FIRST_ROWS, ROWS);
  return (
    <section aria-labelledby={id} className="space-y-1.5" data-kind={k.kind}>
      <SectionHeading id={id} level={level} label={label} {...countOf(k, rows.length)} />
      <p className="text-xs text-text-muted">{k.reason}</p>
      <ul ref={list} className="space-y-1.5" aria-label={label}>
        {shown.map((row) =>
          "item" in row ? (
            <Row key={row.key} rowKey={row.key} item={row.item} opens={spec?.opens ?? null} served={served} />
          ) : (
            <EntryRow key={row.key} rowKey={row.key} entry={row.entry} spec={spec} />
          ),
        )}
      </ul>
      {moreLabel && (
        <Link component="button" type="button" size="sm" onClick={showMore}>
          Show the other {rows.length - shown.length} listed
        </Link>
      )}
    </section>
  );
}

function Row({
  rowKey,
  item,
  opens,
  served,
}: {
  rowKey: string;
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
    // The row takes the focus when "Show the other N listed" added it and it holds no link.
    <li className="text-sm" data-row={rowKey} tabIndex={-1}>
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

/** A waiting thing that is not a memory row: its label, then its key when that says more,
 *  its agent, its state in words and since when it waits. It shows no count, no value and
 *  no revision number. */
function EntryRow({ rowKey, entry, spec }: { rowKey: string; entry: WorklistEntry; spec: KindSpec | null }) {
  const linked = useCardLinked();
  const query = spec?.address?.(entry);
  return (
    <li className="text-sm" data-row={rowKey} tabIndex={-1}>
      <div className="flex flex-wrap items-center gap-x-2">
        {query && linked ? (
          <Link
            component="button"
            type="button"
            size="sm"
            className="min-h-9 max-w-full pointer-coarse:min-h-11"
            onClick={() => openQueue(query)}
            aria-label={`Open ${entry.label} in the Review queue`}
          >
            <span className="break-all text-left">{entry.label}</span>
          </Link>
        ) : (
          <span className="break-all text-text">{entry.label}</span>
        )}
        {!!entry.target_key && entry.target_key !== entry.label && (
          <span className="font-mono text-xs break-all text-text-muted">{entry.target_key}</span>
        )}
        {!!entry.agent && entry.agent !== "-" && <AgentBadge agent={entry.agent} />}
      </div>
      <p className="text-xs text-text-muted tabular">
        {spec?.stateWords?.(entry.state) ?? kindWords(entry.state)} · waiting since{" "}
        <ListTime time={entry.waiting_since} />
      </p>
    </li>
  );
}
