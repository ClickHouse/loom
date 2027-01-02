import { useId, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import {
  collapseMemoryDuplicates,
  listDocumentDuplicates,
  listMemoryDuplicates,
  repairOrphanDuplicates,
  resolveMemoryDuplicate,
  retireDocumentDuplicate,
  COLLAPSE_PAIRS,
  DUPLICATE_LIST_LIMIT,
  type Scope,
  type DocumentDuplicateCluster,
  type MemoryDuplicateCluster,
  type MemoryDuplicateDecision,
} from "../../api";
import { errorLine } from "../../lib/errorWords";
import { fmtInt, formatValue, SENSITIVE_READ_BY_KEY, truncate } from "../../lib/format";
import { useIdentity, useStore } from "../../lib/state";
import { deleteAdds, restingNow } from "../../lib/upstream";
import { useLastPageFocus } from "../../lib/useLastPageFocus";
import { useRestingOn } from "../../lib/useRestingOn";
import { useAbortableEffect } from "../../lib/hooks";
import type { ListedOriginal } from "../../lib/place";
import { matchesMemoryId, useMemoryById } from "../../lib/useMemoryById";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { ListState } from "../../components/ui/ListState";
import { RowMenu } from "../../components/ui/RowMenu";
import { Loading, Panel, SectionHeading } from "../../components/ui";
import { ambiguousIds, DuplicateReview, duplicateLabels } from "./DuplicateReview";
import { ReviewItemLinks } from "./ReviewItemLinks";
import { ApiError } from "../../lib/errors";
import { queueReadSignal } from "./queueReadSignal";
import { NearDuplicateMerges } from "./NearDuplicateMerges";
import { MemoryKey, useMemoryLookup } from "./ReviewMemoryKey";

/**
 * Duplicates — the memories stored as a duplicate of another and the documents that hold
 * the same content, each settled by hand, the namespace-wide repairs (mark the search rows
 * of duplicates so search skips them, bring back duplicates whose canonical is gone), and
 * one agent's near-duplicates, previewed and merged by ticked cluster.
 */
export function DuplicatesPanel({
  onDecided,
  view = "all",
}: {
  onDecided?: () => void;
  view?: "all" | "documents" | "merges";
}) {
  const identity = useIdentity();
  const beginLookup = useMemoryLookup(view !== "documents");
  const scope = { org: identity.org, namespace: identity.namespace };
  const [reload, setReload] = useState(0);
  // Each decision and repair reads the lists again, and the page's counts.
  const refresh = () => {
    setReload((n) => n + 1);
    onDecided?.();
  };
  return (
    <div className="space-y-6">
      <p className="m-0 text-sm text-text-muted">
        Duplicates repeat the same fact. Conflicts can give different answers.
      </p>
      {view === "all" && (
        <>
          <MemoryDuplicates beginLookup={beginLookup} scope={scope} reload={reload} onDone={refresh} />
          <Repairs scope={scope} onDone={refresh} />
        </>
      )}
      {view !== "documents" && (
        <NearDuplicateMerges
          key={`${scope.org}/${scope.namespace}`}
          beginLookup={beginLookup}
          scope={scope}
          onDone={refresh}
        />
      )}
      {view !== "merges" && <DocumentDuplicates scope={scope} reload={reload} onDone={refresh} />}
    </div>
  );
}

/** One list's read: its rows, its own error, and whether a refresh is out. A refresh keeps
 *  the rows on screen. */
function useDuplicateList<T>(scope: Scope, reload: number, read: (signal: AbortSignal) => Promise<T[]>) {
  const [rows, setRows] = useState<T[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setBusy(true);
      read(queueReadSignal(signal))
        .then((r) => live() && setRows(r))
        .catch((e) => live() && setError(e))
        .finally(() => live() && setBusy(false));
    },
    [scope.org, scope.namespace, reload, retry],
  );
  // Keep existing groups visible. An earlier empty result says nothing about a pending read.
  const visible = busy && rows?.length === 0 ? null : rows;
  return { rows: visible, error, busy, retry: () => setRetry((n) => n + 1) };
}

/** Says the list stops at the server's cap. */
function CapNote({ shown }: { shown: number }) {
  if (shown < DUPLICATE_LIST_LIMIT) return null;
  return (
    <p className="mt-2 text-xs text-text-muted">
      Showing the {DUPLICATE_LIST_LIMIT} largest groups. Resolve some to see more.
    </p>
  );
}

function CopyCount({ groups }: { groups: MemoryDuplicateCluster[] }) {
  const copies = groups.reduce((total, group) => total + group.dup_count, 0);
  return (
    <p className="mb-2 text-sm text-text-muted">
      {fmtInt(copies)} {copies === 1 ? "copy" : "copies"} in {groups.length} loaded{" "}
      {groups.length === 1 ? "group" : "groups"}. The Duplicates tab counts copies of memories across all groups.
      Originals, documents and suggested merges are separate.
    </p>
  );
}

function MemoryDuplicates({
  scope,
  reload,
  onDone,
  beginLookup,
}: {
  scope: Scope;
  reload: number;
  onDone: () => void;
  beginLookup: () => AbortSignal;
}) {
  const [visible, setVisible] = useState(5);
  const list = useDuplicateList(scope, reload, (signal) =>
    listMemoryDuplicates(scope, { signal }).then((r) => r.clusters ?? []),
  );
  const section = useRef<HTMLElement>(null);
  const identify = useMemo(() => duplicateLabels(list.rows ?? []), [list.rows]);
  const copies = () => Array.from(section.current?.querySelectorAll<HTMLElement>("[data-copy-id]") ?? []);
  const markShown = useLastPageFocus({
    loading: list.busy,
    more: visible < (list.rows?.length ?? 0),
    rows: () => copies().map((el) => [el.dataset.copyId ?? "", el]),
    fallback: () => section.current,
  });
  const settled = () => {
    // The row that was decided unmounts; focus goes to the section.
    section.current?.focus();
    onDone();
  };
  return (
    <section ref={section} tabIndex={-1} className="outline-none" aria-busy={list.busy || undefined}>
      <SectionHeading label="Duplicate memories" level={2} />
      {list.error ? (
        <ListState kind="error" things="duplicate memories" error={list.error} onRetry={list.retry} />
      ) : list.rows === null ? (
        <Loading label="Loading duplicate memories" />
      ) : list.rows.length === 0 ? (
        <p className="text-sm text-text-muted">No duplicate memory groups to review.</p>
      ) : (
        <>
          <CopyCount groups={list.rows} />
          {list.rows.slice(0, visible).some((c) => hasOriginal(c) && c.duplicates.length > 0) && (
            <p className="mb-2 text-sm text-text-muted">
              The original is the canonical memory Loom keeps in search. Open a copy to compare both texts.
            </p>
          )}
          <CapNote shown={list.rows.length} />
          <DuplicateReview scope={scope} groups={list.rows} held={list.busy} onDone={settled} />
          <ul className="space-y-3">
            {list.rows.slice(0, visible).map((c) => (
              <MemoryCluster
                identify={identify}
                beginLookup={beginLookup}
                key={c.canonical_id || c.duplicates[0]?.memory_id}
                scope={scope}
                cluster={c}
                held={list.busy}
                onDone={settled}
              />
            ))}
          </ul>
          {visible < list.rows.length && (
            <Button
              htmlType="button"
              type="secondary"
              onClick={() => {
                markShown(copies().map((el) => el.dataset.copyId ?? ""));
                setVisible((n) => n + 5);
              }}
            >
              Show more groups ({visible} of {list.rows.length})
            </Button>
          )}
        </>
      )}
    </section>
  );
}

// A live original can have an empty key. Deleted originals lose the timestamp too.
function hasOriginal(group: MemoryDuplicateCluster) {
  return (
    Boolean(group.canonical_id && (group.canonical_key || group.canonical_created_at)) && !ambiguousIds(group).length
  );
}

type Identify = ReturnType<typeof duplicateLabels>;

function MemoryCluster({
  identify,
  beginLookup,
  scope,
  cluster,
  held,
  onDone,
}: {
  scope: Scope;
  cluster: MemoryDuplicateCluster;
  identify: Identify;
  beginLookup: () => AbortSignal;
  /** The list is being read again: a decided pair's buttons stay off until it answers. */
  held: boolean;
  onDone: () => void;
}) {
  const [working, setWorking] = useState(false);
  const busy = working || held;
  // memory.dedup_resolve checks confirm_canonical_key in Unicode characters.
  const missingRevision = cluster.duplicates.some((d) => d.pair_revision === "");
  const canDecide =
    !missingRevision &&
    hasOriginal(cluster) &&
    !!cluster.canonical_key &&
    Array.from(cluster.canonical_key).length <= 256;
  useRestingOn(scope, canDecide ? [cluster.canonical_key, ...cluster.duplicates.map((d) => d.memory_key)] : []);
  const shared = ambiguousIds(cluster);
  if (shared.length) {
    const names = new Set([cluster.canonical_key, ...cluster.duplicates.map((d) => d.memory_key)].filter(Boolean));
    return (
      <li tabIndex={-1} data-copy-id={cluster.duplicates[0]?.memory_id}>
        <Panel>
          <p className="text-sm">Loom can’t resolve this group. Multiple records use the same memory ID.</p>
          <p className="mt-1 text-xs text-text-muted">
            This can happen after a restore. Check the writer, user and session in Memories before deciding which record
            to keep.
          </p>
          <div className="my-2 space-y-1 font-mono text-xs [overflow-wrap:anywhere]">
            {[...names].map((name) => (
              <div key={name}>{name}</div>
            ))}
            {shared.map((id) => (
              <div key={id} className="text-text-muted">
                ID {id}
              </div>
            ))}
          </div>
          <ReviewItemLinks memoriesOnly />
        </Panel>
      </li>
    );
  }
  if (!hasOriginal(cluster)) {
    return (
      <li tabIndex={-1} data-copy-id={cluster.duplicates[0]?.memory_id}>
        <Panel>
          <p className="text-sm">
            {cluster.dup_count} duplicate{cluster.dup_count === 1 ? "" : "s"} of{" "}
            {cluster.canonical_id ? "a deleted memory" : "an unavailable memory"}
            {cluster.dup_count > cluster.duplicates.length && `, ${cluster.duplicates.length} listed`}:{" "}
            <span className="font-mono text-xs [overflow-wrap:anywhere]">
              {cluster.duplicates.map((d) => identify(d.memory_key, d.memory_id)).join(", ")}
            </span>
          </p>
          {cluster.canonical_id && (
            <p className="mt-1 text-xs text-text-muted">Repair orphaned duplicates brings them back.</p>
          )}
        </Panel>
      </li>
    );
  }

  const others = cluster.dup_count - 1;
  const decide = async (copy: MemoryDuplicateCluster["duplicates"][number], decision: MemoryDuplicateDecision) => {
    // Keeping one of the two deletes the other; it can be restored for 14 days.
    if (decision !== "keep_both") {
      const keepsDuplicate = decision === "keep_duplicate";
      const orphaned =
        keepsDuplicate && others > 0
          ? ` ${others === 1 ? "The other copy loses its" : "The other " + others + " copies lose their"} link to the original. Use Repair orphaned duplicates to bring ${others === 1 ? "it" : "them"} back.`
          : "";
      const original = `${cluster.canonical_key} (${cluster.canonical_agent || "Unnamed writer"}, ID ${cluster.canonical_id})`;
      const duplicate = `${copy.memory_key || "Unnamed memory"} (${copy.agent || "Unnamed writer"}, ID ${copy.memory_id})`;
      const [removed, kept] = keepsDuplicate ? [original, duplicate] : [duplicate, original];
      const resting = restingNow(scope, [keepsDuplicate ? cluster.canonical_key : copy.memory_key]);
      const ok = await confirmAction({
        title: keepsDuplicate ? "Delete the original?" : "Delete this copy?",
        message: `Delete ${removed}. Keep ${kept}. Restore the deleted memory within 14 days from Memories → Recently deleted.${orphaned}${
          resting ? ` ${deleteAdds(resting.n)}` : ""
        }`,
        confirmLabel: "Delete",
        danger: true,
      });
      if (!ok) return;
    }
    setWorking(true);
    try {
      const result = await resolveMemoryDuplicate(scope, cluster, copy.memory_id, decision);
      if (decision === "keep_duplicate" && !result.canonical_tombstoned) {
        // Rewritten or deleted since the call read it: the pair is settled all the same.
        toast(`${cluster.canonical_key} changed or was deleted meanwhile; this did not delete it`, "error");
      } else {
        toast("Resolved", "ok");
      }
      onDone();
    } catch (e) {
      toastError("Resolve failed", e);
      if (
        e instanceof ApiError &&
        ["DEDUP_AMBIGUOUS_ID", "DEDUP_PAIR_CHANGED", "DEDUP_PAIR_NOT_FOUND"].includes(e.code)
      )
        onDone();
    } finally {
      setWorking(false);
    }
  };
  return (
    <li>
      <Panel>
        <p className="text-xs text-text-muted [overflow-wrap:anywhere]">
          {cluster.dup_count + 1} memories · Original{" "}
          <span className="font-mono text-text">{identify(cluster.canonical_key, cluster.canonical_id)}</span> ·{" "}
          {cluster.canonical_agent || "Unnamed writer"}
          {cluster.dup_count > cluster.duplicates.length &&
            ` · ${cluster.duplicates.length} of its ${cluster.dup_count} duplicates shown`}
        </p>
        {!canDecide && (
          <p className="mt-1 text-xs text-text-muted">
            {missingRevision
              ? "Loom couldn’t verify the current records. Reload the queue before deciding."
              : "Compare only. To resolve these copies, Loom needs an original key of 1 to 256 characters."}
          </p>
        )}
        <ul className="mt-2 space-y-2">
          {cluster.duplicates.map((d) => (
            <DuplicateRow
              identify={identify}
              beginLookup={beginLookup}
              key={d.pair_revision || d.memory_id}
              scope={scope}
              cluster={cluster}
              duplicate={d}
              busy={busy}
              decide={canDecide ? decide : undefined}
            />
          ))}
        </ul>
      </Panel>
    </li>
  );
}

/** One duplicate of a pair: its key, which opens its text beside the canonical's, its agent,
 *  and the decisions on the pair. */
function DuplicateRow({
  identify,
  beginLookup,
  scope,
  cluster,
  duplicate: d,
  busy,
  decide,
}: {
  scope: Scope;
  cluster: MemoryDuplicateCluster;
  identify: Identify;
  beginLookup: () => AbortSignal;
  duplicate: MemoryDuplicateCluster["duplicates"][number];
  busy: boolean;
  decide?: (copy: MemoryDuplicateCluster["duplicates"][number], decision: MemoryDuplicateDecision) => Promise<void>;
}) {
  const [comparing, setComparing] = useState(false);
  const label = identify(d.memory_key, d.memory_id);
  const controls = useRef<HTMLDivElement>(null);
  const texts = useId();
  // Retry leaves with the failure it answers: the focus waits on the row's key, not on the page.
  const key = useRef<HTMLButtonElement>(null);
  const refocus = () => key.current?.focus();
  return (
    <li>
      <div
        ref={controls}
        className="grid scroll-mb-28 grid-cols-[minmax(0,1fr)_auto_auto] items-center gap-x-2 gap-y-1 sm:grid-cols-[minmax(0,1fr)_minmax(0,0.4fr)_auto_auto]"
      >
        <button
          ref={key}
          data-copy-id={d.memory_id}
          type="button"
          aria-expanded={comparing}
          aria-controls={comparing ? texts : undefined}
          onClick={() => {
            // The key can sit on the last visible line, above the row's actions.
            if (!comparing) controls.current?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
            setComparing(!comparing);
          }}
          className="col-span-full flex min-w-0 cursor-pointer items-center gap-1 text-left font-mono text-xs text-text underline-offset-2 hover:underline sm:col-span-1 pointer-coarse:min-h-11"
        >
          <Icon name={comparing ? "chevron-down" : "chevron-right"} size="xs" aria-hidden="true" className="shrink-0" />
          <span className="min-w-0 [overflow-wrap:anywhere]">{label}</span>
        </button>
        <span className="min-w-0 text-xs text-text-muted [overflow-wrap:anywhere]">
          {d.agent ? `Agent ${d.agent}` : "Unnamed writer"}
        </span>
        {decide && (
          <>
            <Button
              type="secondary"
              htmlType="button"
              disabled={busy}
              aria-label={`Keep both: ${label}`}
              onClick={() => void decide(d, "keep_both")}
            >
              Keep both
            </Button>
            <RowMenu
              name={label}
              items={[
                {
                  label: "Delete original…",
                  disabled: busy,
                  danger: true,
                  onSelect: () => void decide(d, "keep_duplicate"),
                },
                {
                  label: "Delete this copy…",
                  disabled: busy,
                  danger: true,
                  onSelect: () => void decide(d, "keep_canonical"),
                },
              ]}
            />
          </>
        )}
      </div>
      {comparing && (
        <div id={texts} className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
          <MemoryText
            beginLookup={beginLookup}
            scope={scope}
            memoryId={cluster.canonical_id}
            memKey={cluster.canonical_key}
            agent={cluster.canonical_agent}
            displayKey={identify(cluster.canonical_key, cluster.canonical_id)}
            label="Original"
            refocus={refocus}
          />
          <MemoryText
            beginLookup={beginLookup}
            scope={scope}
            memoryId={d.memory_id}
            memKey={d.memory_key}
            agent={d.agent}
            listedOriginal={{
              memoryId: cluster.canonical_id,
              memoryKey: cluster.canonical_key,
              agent: cluster.canonical_agent,
            }}
            displayKey={label}
            label="Duplicate"
            refocus={refocus}
          />
        </div>
      )}
    </li>
  );
}

/** The most characters of a memory's text the comparison shows. */
const COMPARED_CHARS = 600;

/** One memory of a pair as a person compares it, read by id when the comparison opens: the
 *  list answers keys only. A high row shows as read by key, as on a conflict's card. An id
 *  that reads nothing, or a row of another namespace, is not this pair's to show: the read
 *  answers nothing too when more than one namespace the caller reads holds the id. */
function MemoryText({
  listedOriginal,
  agent,
  displayKey,
  beginLookup,
  scope,
  memoryId,
  memKey,
  label,
  refocus,
}: {
  scope: Scope;
  beginLookup: () => AbortSignal;
  memoryId: string;
  memKey: string;
  agent: string;
  listedOriginal?: ListedOriginal;
  displayKey: string;
  label: string;
  refocus: () => void;
}) {
  const { row, error, retry } = useMemoryById(scope.org, memoryId);
  return (
    <Panel tone="surface-2" padding="sm">
      <div className="text-xs text-text-muted">{label}</div>
      <div className="my-1 text-xs text-text-muted [overflow-wrap:anywhere]">
        <span>{agent ? `Writer ${agent}` : "Unnamed writer"}</span>
        {memKey === displayKey && (
          <>
            {" "}
            · <span className="font-mono">ID {memoryId}</span>
          </>
        )}
      </div>
      <div className="mb-1">
        <MemoryKey
          memoryId={memoryId}
          memKey={memKey}
          agent={agent}
          listedOriginal={listedOriginal}
          includeId={displayKey !== memKey}
          beginLookup={beginLookup}
        />
      </div>
      {error ? (
        <p className="m-0 flex flex-wrap items-center gap-2 text-sm">
          <span role="alert">Couldn't read its text: {errorLine(error, { read: true })}</span>
          <Button
            type="secondary"
            htmlType="button"
            aria-label={`Retry reading ${displayKey}`}
            onClick={() => {
              refocus();
              retry();
            }}
          >
            Retry
          </Button>
        </p>
      ) : row === undefined ? (
        <Loading label={`Reading ${displayKey}`} layout="inline" />
      ) : row === null || !matchesMemoryId(row, scope.namespace, memoryId, memKey, agent) ? (
        <p className="m-0 text-sm text-text-muted">Its text cannot be read here.</p>
      ) : row.sensitivity === "high" ? (
        <p className="m-0 text-sm text-text-muted">{SENSITIVE_READ_BY_KEY}</p>
      ) : (
        <p className="m-0 whitespace-pre-wrap break-words text-sm">
          {truncate(formatValue(row.value), COMPARED_CHARS)}
        </p>
      )}
    </Panel>
  );
}

function DocumentDuplicates({ scope, reload, onDone }: { scope: Scope; reload: number; onDone: () => void }) {
  const list = useDuplicateList(scope, reload, (signal) =>
    listDocumentDuplicates(scope, { signal }).then((r) => r.doc_clusters ?? []),
  );
  const section = useRef<HTMLElement>(null);
  const settled = () => {
    section.current?.focus();
    onDone();
  };
  return (
    <section ref={section} tabIndex={-1} className="outline-none" aria-busy={list.busy || undefined}>
      <SectionHeading label="Duplicate documents" level={2} />
      {list.error ? (
        <ListState kind="error" things="duplicate documents" error={list.error} onRetry={list.retry} />
      ) : list.rows === null ? (
        <Loading label="Loading duplicate documents" />
      ) : list.rows.length === 0 ? (
        <p className="text-sm text-text-muted">No duplicate document groups to review.</p>
      ) : (
        <>
          <p className="mb-2 text-sm text-text-muted">
            Loom ignores differences in spacing when it groups documents. Open each one to check the formatting,
            especially in code. Retiring a copy removes it from search.
          </p>
          <ul className="space-y-3">
            {list.rows.map((c) => (
              <DocumentCluster key={c.content_sha256} scope={scope} cluster={c} held={list.busy} onDone={settled} />
            ))}
          </ul>
          <CapNote shown={list.rows.length} />
        </>
      )}
    </section>
  );
}

/** The oldest document is kept, and each other address is listed once: a copy is retired by
 *  its address, so one at the kept document's address would retire the kept one. */
export function keptAndCopies(docs: DocumentDuplicateCluster["docs"]) {
  const [keep, ...rest] = [...docs].sort((a, b) => a.ingested_at.localeCompare(b.ingested_at));
  const copies = new Map<string, (typeof docs)[number]>();
  for (const d of rest) if (d.source_uri !== keep.source_uri && !copies.has(d.source_uri)) copies.set(d.source_uri, d);
  return { keep, copies: [...copies.values()] };
}

function DocumentLink({ doc }: { doc: DocumentDuplicateCluster["docs"][number] }) {
  const openDocument = useStore((s) => s.openDocument);
  const title = doc.title && doc.title !== doc.source_uri ? doc.title : "";
  return (
    <Link
      component="button"
      type="button"
      size="sm"
      className="max-w-full text-left underline"
      aria-label={title ? `Open document ${title}, ${doc.source_uri}` : `Open document ${doc.source_uri}`}
      onClick={() => openDocument(doc.source_uri)}
    >
      <span className="min-w-0 whitespace-normal">
        {title && <span className="block break-words">{title}</span>}{" "}
        <span className="block break-all font-mono text-xs">{doc.source_uri}</span>
      </span>
    </Link>
  );
}

function DocumentCluster({
  scope,
  cluster,
  held,
  onDone,
}: {
  scope: Scope;
  cluster: DocumentDuplicateCluster;
  held: boolean;
  onDone: () => void;
}) {
  const { keep, copies } = keptAndCopies(cluster.docs);
  const [working, setWorking] = useState(false);
  const busy = working || held;
  const retire = async (uri: string) => {
    const ok = await confirmAction({
      title: `Retire ${uri}?`,
      message: `It is superseded by ${keep.source_uri}, the oldest copy, and leaves search.`,
      confirmLabel: "Retire",
      danger: true,
    });
    if (!ok) return;
    setWorking(true);
    try {
      await retireDocumentDuplicate(scope, keep.source_uri, uri);
      toast("Copy retired", "ok");
      onDone();
    } catch (e) {
      toastError("Retire failed", e);
    } finally {
      setWorking(false);
    }
  };
  return (
    <li>
      <Panel>
        <p className="text-xs text-text-muted">
          Stays in search
          {cluster.doc_count > cluster.docs.length &&
            ` · Oldest of the ${cluster.docs.length} shown out of ${cluster.doc_count} documents`}
        </p>
        <DocumentLink doc={keep} />
        {copies.length === 0 && (
          <p className="mt-2 text-xs text-text-muted">
            Every listed copy has the kept document's address: nothing to retire.
          </p>
        )}
        {copies.length > 0 && (
          <ul className="mt-2 space-y-2">
            {copies.map((d) => (
              <li key={d.doc_id} className="flex flex-col items-start gap-2 sm:flex-row sm:items-center">
                <span className="max-w-full min-w-0 sm:flex-1">
                  <DocumentLink doc={d} />
                </span>
                <Button
                  type="danger"
                  htmlType="button"
                  disabled={busy}
                  aria-label={`Retire copy: ${d.source_uri}`}
                  onClick={() => void retire(d.source_uri)}
                >
                  Retire copy
                </Button>
              </li>
            ))}
          </ul>
        )}
      </Panel>
    </li>
  );
}

type Question = { title: string };

/** The namespace-wide repairs. Each asks before it writes. */
function Repairs({ scope, onDone }: { scope: Scope; onDone: () => void }) {
  const [busy, setBusy] = useState(false);

  /** `ask` answers the confirmation to show, or null after saying there is nothing to do. */
  const run = async (ask: () => Promise<Question | null>, apply: () => Promise<string>) => {
    setBusy(true);
    try {
      const question = await ask();
      if (question === null) return;
      if (!(await confirmAction({ confirmLabel: "Run", ...question }))) return;
      toast(await apply(), "ok");
      onDone();
    } catch (e) {
      toastError("Failed", e);
    } finally {
      setBusy(false);
    }
  };
  const nothingToDo = (message: string) => {
    toast(message, "info");
    return null;
  };

  const restamp = () =>
    run(
      async () => {
        const r = await collapseMemoryDuplicates(scope, true);
        // The op reads the same first pairs every call: past them, nothing is known.
        const among = r.truncated ? ` among the first ${COLLAPSE_PAIRS.toLocaleString()} duplicate pairs` : "";
        if (r.mirror_stale === 0)
          return nothingToDo(
            r.truncated ? `No search row needs marking${among}.` : "Search already skips every duplicate.",
          );
        return {
          title: `Mark ${r.mirror_stale} search row${r.mirror_stale === 1 ? "" : "s"} of duplicates${among} so search skips them?`,
        };
      },
      async () => {
        const r = await collapseMemoryDuplicates(scope, false);
        return `Marked ${r.restamped} search row${r.restamped === 1 ? "" : "s"}.`;
      },
    );
  const repair = () =>
    run(
      async () => {
        const r = await repairOrphanDuplicates(scope, true);
        if (r.candidates === 0) return nothingToDo("No duplicate has lost its canonical.");
        return {
          title: `Bring back ${r.candidates} duplicate${r.candidates === 1 ? "" : "s"} whose canonical is gone?`,
        };
      },
      async () => {
        const n = (await repairOrphanDuplicates(scope, false)).reactivated;
        return `Brought back ${n} duplicate${n === 1 ? "" : "s"}.`;
      },
    );

  return (
    <Panel>
      <SectionHeading label="Repairs" level={2} />
      <div className="mt-2 flex flex-wrap items-end gap-2">
        <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void restamp()}>
          Hide duplicates from search
        </Button>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void repair()}>
          Repair orphaned duplicates
        </Button>
      </div>
    </Panel>
  );
}
