import { Fragment, lazy, Suspense, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import { vectorSearchStatus, type VectorClassStatus, type VectorScopeStatus, type VectorSearchStatus } from "../api";
import { PageLink } from "../components/PageLink";
import { Skeleton } from "../components/Skeleton";
import { LoadingSkeleton } from "../components/ui";
import { ListState } from "../components/ui/ListState";
import { ListTime } from "../components/ui/ListTime";
import { parseChTime } from "../lib/chTime";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { useAbortableEffect, useVisiblePoll } from "../lib/hooks";
import { BUILT, LAST_VERIFIED, deadRowsPart, modelPart, partsPart } from "../lib/indexStateWords";
import { isCollectionName } from "../lib/namespace";
import { isOpAbsent } from "../lib/opAbsent";
import { useStore } from "../lib/state";
import { useOpReason } from "../lib/useOpReason";
import {
  FALLBACK_LABEL,
  budgetText,
  classLabel,
  copyNote,
  copyText,
  defaultNote,
  methodLabel,
  noBuildComing,
  phaseWord,
  progressText,
  scopeLabel,
  servingText,
  settable,
  size,
  transient,
} from "../lib/vectorMethods";

// The change dialog loads with the first Change pressed.
const VectorSearchChangeDialog = lazy(() =>
  import("./VectorSearchChangeDialog").then((m) => ({ default: m.VectorSearchChangeDialog })),
);

// How often the status is read again while a scope's phase or a copy moves on by itself.
const POLL_MS = 10_000;

// How the server counted a scope's memory, after the figure.
const COUNTED_BY: Record<string, string> = {
  observed: " loaded (observed)",
  block_capacity: " loaded (block model)",
};

/** A row's key, which the viewer's `agent#<n>` scopes keep apart too. */
const rowKey = (cls: VectorClassStatus, s: VectorScopeStatus) => `${cls.vector_class}/${s.scope}`;

/** The clusters of a scope with an `ivf` block, in the words the command line prints them:
 *  the serving generation and its clusters, or the copy read as one cluster, then the
 *  probes, the codes multiplier, the last check's recall, the fresh tier and whether
 *  upkeep is due, each part the answer holds. */
function ivfText(scope: VectorScopeStatus): string {
  const ivf = scope.ivf;
  if (!ivf) return "";
  let parts: string[] = [];
  if (scope.generation === 0) {
    parts = ["read as one cluster"];
  } else {
    if (scope.generation) parts.push(`generation ${fmtInt(scope.generation)}`);
    if (scope.clusters) parts.push(`${fmtInt(scope.clusters)} clusters`);
    if (ivf.clusters_capped_by && parts.length) parts[parts.length - 1] += ` (capped by ${ivf.clusters_capped_by})`;
  }
  parts.push(`probes ${fmtInt(ivf.probes)}`, `multiplier ${fmtInt(ivf.codes_multiplier)}`);
  if (typeof scope.recall === "number") {
    const strict =
      typeof ivf.checked_recall_strict === "number" ? ` (strict ${ivf.checked_recall_strict.toFixed(3)})` : "";
    parts.push(`recall ${scope.recall.toFixed(3)}${strict}`);
  }
  if (typeof scope.fresh_rows === "number") parts.push(`fresh tier ${fmtInt(scope.fresh_rows)} rows`);
  if (scope.recentre_due) parts.push("upkeep due");
  return `ivf: ${parts.join(", ")}`;
}

/** What a ready graph that serves holds: for the documents of the whole namespace its
 *  checked recall, then its sizes, and one line of what it is built of, when it was built
 *  and last verified, its parts and its dead rows. A number is drawn as answered, zero
 *  included, and a part whose field the answer lacks is left out. */
function GraphFacts({ cls, scope }: { cls: VectorClassStatus; scope: VectorScopeStatus }) {
  if (scope.phase !== "ready" || scope.configured !== "hnsw" || scope.serving !== "hnsw") return null;
  const said: string[] = [];
  if (cls.vector_class === "documents" && !scope.scope && typeof scope.recall === "number") {
    said.push(
      `Checked on 30 of this namespace's own chunks: ${Math.round(scope.recall * 300)} of 300 true results found.`,
    );
  }
  if (typeof scope.memory_bytes === "number") {
    const counted = COUNTED_BY[scope.memory_counted_by ?? ""] ?? "";
    said.push(
      `The index takes ${size(scope.storage_bytes ?? 0)} on disk and ${size(scope.memory_bytes)} of ClickHouse memory${counted}.`,
    );
  }
  const parts: { text: string; time?: string | null }[] = [];
  if (cls.embedding_model && cls.embedding_dim > 0)
    parts.push({ text: modelPart(cls.embedding_model, cls.embedding_dim) });
  // `ListTime` draws nothing for a time it cannot read, so its lead-in takes the same test.
  if (parseChTime(scope.built_at)) parts.push({ text: BUILT, time: scope.built_at });
  if (parseChTime(scope.verified_at)) parts.push({ text: LAST_VERIFIED, time: scope.verified_at });
  if (typeof scope.parts === "number") parts.push({ text: partsPart(scope.parts) });
  if (typeof scope.dead_share === "number") parts.push({ text: deadRowsPart(scope.dead_share) });
  return (
    <>
      {said.length > 0 && <p className="m-0 text-xs text-text-muted">{said.join(" ")}</p>}
      {parts.length > 0 && (
        <p className="m-0 break-words text-xs text-text-muted" data-testid="vector-search-index">
          {parts.map(({ text, time }, i) => (
            <Fragment key={text}>
              {i > 0 && " · "}
              {text}
              {time && (
                <>
                  {" "}
                  <ListTime time={time} />
                </>
              )}
            </Fragment>
          ))}
        </p>
      )}
    </>
  );
}

/** Each ClickHouse replica of a graph searches can read, and whether it has loaded the
 *  graph: searches use it only once every replica has. */
function ReplicaLines({ scope }: { scope: VectorScopeStatus }) {
  const replicas = scope.replicas ?? [];
  if (replicas.length === 0) return null;
  return (
    <ul className="m-0 list-none space-y-0.5 p-0 text-xs text-text-muted" data-testid="vector-search-replicas">
      {replicas.map((r) => (
        <li key={r.replica} className="break-words">
          Replica {r.replica}:{" "}
          {r.warm ? (
            <>
              loaded
              {parseChTime(r.warmed_at) && (
                <>
                  {" "}
                  <ListTime time={r.warmed_at} />
                </>
              )}
              {typeof r.warmup_seconds === "number" && `, ${fmtInt(Math.round(r.warmup_seconds))} s after a restart`}
            </>
          ) : (
            "not loaded yet, searches read the fallback"
          )}
        </li>
      ))}
    </ul>
  );
}

/** A scope's state: its phase with the server's progress, the server's sentence on it, each
 *  warning, and what its clusters or its graph hold. A scope no build moves on (one on a
 *  default no build reads, or any while every index is switched off) waits for none: the
 *  server's sentence says so without the phase. */
function StateCell({ cls, scope }: { cls: VectorClassStatus; scope: VectorScopeStatus }) {
  const notes = [scope.detail ?? "", ...(scope.warnings ?? []).map((w) => w.text)].filter(Boolean);
  return (
    <div className="min-w-0 space-y-0.5 whitespace-normal">
      {!noBuildComing(scope) && <p className="m-0">{progressText(scope)}</p>}
      {notes.map((note) => (
        <p key={note} className="m-0 text-xs text-text-muted">
          {note}
        </p>
      ))}
      {scope.ivf && <p className="m-0 break-words text-xs text-text-muted">{ivfText(scope)}</p>}
      <GraphFacts cls={cls} scope={scope} />
      <ReplicaLines scope={scope} />
    </div>
  );
}

/** One class's table: a row a scope, with its configured and serving methods and its
 *  state, and a Change button on each row a caller who may change it sets from here. */
function ClassTable({
  cls,
  onChange,
}: {
  cls: VectorClassStatus;
  onChange: ((scope: VectorScopeStatus) => void) | null;
}) {
  const captionId = useId();
  const name = classLabel(cls.vector_class);
  return (
    <section className="min-w-0 space-y-1" aria-labelledby={captionId}>
      <p id={captionId} className="m-0 text-sm font-medium text-text">
        {name}
      </p>
      {cls.vector_copy && (
        <p className="m-0 text-xs text-text-muted" data-testid="vector-search-copy">
          {copyText(cls.vector_copy)}
          {cls.vector_copy.state === "backfilling" && parseChTime(cls.vector_copy.started_at) && (
            <>
              {" since "}
              <ListTime time={cls.vector_copy.started_at} />
            </>
          )}
          {copyNote(cls.vector_copy)}
        </p>
      )}
      <Table
        aria-labelledby={captionId}
        size="sm"
        headers={[
          { label: "Scope" },
          { label: "Configured" },
          { label: "Serving" },
          { label: "State" },
          ...(onChange ? [{ label: <span className="sr-only">Change</span> }] : []),
        ]}
        rows={cls.scopes.map((scope) => ({
          id: rowKey(cls, scope),
          items: [
            { label: scopeLabel(scope), overflowMode: "wrap" as const },
            {
              label: (
                <span className="whitespace-normal">
                  {methodLabel(scope.configured)}
                  {scope.source === "default" && (
                    <span className="block text-xs text-text-muted">{defaultNote(scope.scope)}</span>
                  )}
                  {/* What a graph's searches read while it cannot serve; no other method reads it. */}
                  {scope.fallback && scope.configured === "hnsw" && (
                    <span className="block text-xs text-text-muted">
                      {`Falls back to the ${FALLBACK_LABEL[scope.fallback].toLowerCase()}`}
                    </span>
                  )}
                </span>
              ),
            },
            { label: servingText(scope), overflowMode: "wrap" as const },
            { label: <StateCell cls={cls} scope={scope} />, overflowMode: "wrap" as const },
            ...(onChange
              ? [
                  {
                    label: settable(cls.vector_class, scope.scope) ? (
                      <Button
                        type="secondary"
                        htmlType="button"
                        aria-label={`Change method: ${name}, ${scopeLabel(scope)}`}
                        onClick={() => onChange(scope)}
                      >
                        Change
                      </Button>
                    ) : null,
                  },
                ]
              : []),
          ],
        }))}
      />
    </section>
  );
}

/** Each class's default method, read-only here: a deployment setting, which a platform
 *  admin changes on Deployment settings, a page only a platform admin opens. */
function ClassDefaults({ status }: { status: VectorSearchStatus }) {
  const home = useStore((s) => s.identity?.namespace ?? "");
  return (
    <ul className="m-0 list-none space-y-0.5 p-0 text-xs text-text-muted" aria-label="Class defaults">
      {status.classes.map((c) => {
        const name = classLabel(c.vector_class).toLowerCase();
        return (
          <li key={c.vector_class}>
            Default for {name}: {methodLabel(c.default)} (deployment setting)
            {status.can_change_defaults && (
              <>
                {" · "}
                <PageLink
                  view="admin:settings"
                  query={{ q: `vector_method_default_${c.vector_class}`, all: "1" }}
                  namespace={home}
                  label={`Change in Deployment settings: the ${name} default`}
                  mono={false}
                >
                  Change in Deployment settings
                </PageLink>
              </>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** A status the server refused: a refusal in its own words (a collection the caller cannot
 *  reach reads the same whether or not it exists), any other failure with Retry. */
function StatusError({ error, retry }: { error: unknown; retry: () => void }) {
  if (error instanceof ApiError && (error.status === 403 || error.status === 404))
    return <p className="m-0 text-sm text-text-muted">{error.serverMessage || error.message}</p>;
  return <ListState kind="error" things="the vector search methods" error={error} onRetry={retry} />;
}

/** The phases a status's rows are in, by row. */
function phases(status: VectorSearchStatus): Map<string, string> {
  return new Map(status.classes.flatMap((c) => c.scopes.map((s) => [rowKey(c, s), s.phase] as const)));
}

/** The rows of `status` whose phase differs from `before`, as the live region says them:
 *  "Memory, Whole namespace: Ready". A scope no build moves on says the server's sentence
 *  in place of its phase, without its full stop, as its row leaves the phase out. */
function phaseChanges(before: Map<string, string>, status: VectorSearchStatus): string {
  return status.classes
    .flatMap((c) =>
      c.scopes.flatMap((s) => {
        const was = before.get(rowKey(c, s));
        if (was === undefined || was === s.phase) return [];
        const word = noBuildComing(s) ? (s.detail ?? "").replace(/\.$/, "") : phaseWord(s.phase);
        return word ? [`${classLabel(c.vector_class)}, ${scopeLabel(s)}: ${word}`] : [];
      }),
    )
    .join(". ");
}

/** What the status read answered: null while it is out, "absent" from a server that does
 *  not serve the operation, else the status or the failure. */
type Read = { status: VectorSearchStatus } | { error: unknown } | "absent" | null;

/**
 * A namespace's vector search methods, in its settings or a collection's (`namespace` is
 * then its `col-` address): each class's default, read-only, then a table for each class
 * the namespace holds, a row a scope with its configured and serving methods and its state.
 * A caller who may change a scope's method gets a Change button on its row, which opens the
 * dialog that shows the change's dry run before anything is sent; `readOnly` (the settings
 * below admin) and any caller the set is refused to get the rows alone. A server that does
 * not serve the operation shows `empty`.
 */
export function NamespaceVectorSearchControl({
  org,
  namespace,
  readOnly = false,
  empty,
}: {
  org: string;
  namespace: string;
  readOnly?: boolean;
  empty: ReactNode;
}) {
  // A collection's role is no row of the namespace list: its settings open for its admin
  // alone, and the server decides the rest.
  const setReason = useOpReason("knowledge.vector_search_set", namespace);
  const canChange = !readOnly && (isCollectionName(namespace) || setReason === null);
  const [read, setRead] = useState<Read>(null);
  // A Retry, or a change confirmed, reads the status again.
  const [reads, setReads] = useState(0);
  const [changing, setChanging] = useState<{ cls: VectorClassStatus; scope: VectorScopeStatus } | null>(null);
  // The live region's sentence: the rows whose phase moved, never a figure.
  const [said, setSaid] = useState("");
  // The newest call's number: an answer to an earlier one never replaces a later one's.
  const calls = useRef(0);
  const shown = useRef<Map<string, string> | null>(null);

  const take = (call: number, status: VectorSearchStatus) => {
    if (call !== calls.current) return;
    if (shown.current) {
      const moved = phaseChanges(shown.current, status);
      if (moved) setSaid(moved);
    }
    shown.current = phases(status);
    setRead({ status });
  };

  useAbortableEffect(
    (signal, live) => {
      const call = ++calls.current;
      vectorSearchStatus({ org, namespace }, { signal })
        .then((status) => live() && take(call, status))
        .catch((error) => live() && call === calls.current && setRead(isOpAbsent(error) ? "absent" : { error }));
    },
    [org, namespace, reads],
  );

  const moving =
    read !== null &&
    read !== "absent" &&
    "status" in read &&
    read.status.classes.some((c) => c.vector_copy?.state === "backfilling" || c.scopes.some((s) => transient(s)));
  useVisiblePoll(
    () => {
      const call = ++calls.current;
      // A read that fails keeps what the last one answered.
      vectorSearchStatus({ org, namespace })
        .then((s) => take(call, s))
        .catch(() => undefined);
    },
    POLL_MS,
    // Not while a change is being weighed: its dialog shows the scope as it opened.
    moving && !changing,
  );

  if (read === "absent") return empty;
  if (read === null)
    return (
      <LoadingSkeleton label="Loading the vector search methods" className="space-y-2">
        <Skeleton className="h-3 w-56" />
        <Skeleton className="h-3 w-24" />
        <Skeleton className="h-20 w-full" />
      </LoadingSkeleton>
    );
  if ("error" in read) return <StatusError error={read.error} retry={() => setReads((n) => n + 1)} />;
  const { status } = read;

  const listed = status.classes.filter((c) => c.scopes.length > 0);
  return (
    <div className="min-w-0 space-y-3">
      {status.org_budget && <p className="m-0 text-xs text-text-muted">{budgetText(status.org_budget)}</p>}
      <ClassDefaults status={status} />
      {listed.length === 0 ? (
        <ListState kind="empty" icon="database" title="This namespace holds no vectors yet." />
      ) : (
        listed.map((c) => (
          <ClassTable
            key={c.vector_class}
            cls={c}
            onChange={canChange ? (scope) => setChanging({ cls: c, scope }) : null}
          />
        ))
      )}
      <p role="status" aria-live="polite" className="sr-only">
        {said}
      </p>
      {changing && (
        <Suspense fallback={null}>
          <VectorSearchChangeDialog
            id={{ org, namespace }}
            cls={changing.cls}
            scope={changing.scope}
            onClose={(changed) => {
              setChanging(null);
              if (changed) setReads((n) => n + 1);
            }}
          />
        </Suspense>
      )}
    </div>
  );
}
