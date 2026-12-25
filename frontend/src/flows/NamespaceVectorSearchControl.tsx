import { Fragment, lazy, Suspense, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import { vectorSearchStatus, type VectorClassDefault, type VectorSearchStatus } from "../api";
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
import { isOpAbsentNotMissing } from "../lib/opAbsent";
import { hasPlatformAdminClaim } from "../lib/role";
import { useStore } from "../lib/state";
import { useOpReason } from "../lib/useOpReason";
import {
  CLASS_LABEL,
  DOCUMENT_METHOD_LABEL,
  METHOD_LABEL,
  PHASE_TEXT,
  size,
  moving,
  phaseDetail,
  phaseOf,
  scopeLabel,
  servingText,
  type Phase,
} from "../lib/vectorMethods";

// The change dialog loads with the first Change pressed.
const VectorSearchChangeDialog = lazy(() =>
  import("./VectorSearchChangeDialog").then((m) => ({ default: m.VectorSearchChangeDialog })),
);

// How often the status is read again while the index's phase moves on by itself.
const POLL_MS = 10_000;

// The one class and scope the status reports: the documents of the whole namespace.
const CLASS = CLASS_LABEL.documents;
const SCOPE = scopeLabel({ scope: "" });

// How the server counted a ready index's memory, after the figure; a server that does not
// say is left unsaid.
const COUNTED_BY: Record<string, string> = {
  observed: " loaded (observed)",
  block_capacity: " loaded (block model)",
};

/** A scope's state: its phase, how far a build has come, and the server's sentence on why
 *  searches do not read its index where the phase does not contradict it (`phaseDetail`). */
function StateCell({ status }: { status: VectorSearchStatus }) {
  const phase = phaseOf(status);
  const progress =
    phase === "building" ? `: ${fmtInt(status.chunks_indexed ?? 0)} of ${fmtInt(status.chunks_live)} chunks` : "";
  const detail = phaseDetail(status);
  return (
    <div className="space-y-0.5 whitespace-normal">
      <p className="m-0">
        {PHASE_TEXT[phase]}
        {progress}
      </p>
      {detail && <p className="m-0 text-xs text-text-muted">{detail}</p>}
    </div>
  );
}

/** What a ready index searches read holds: its checked recall and its sizes, then one line
 *  of what it is built of, when it was built and last verified, its parts and its dead
 *  rows. A number is drawn as answered, zero included, and a part whose field the answer
 *  lacks is left out. Any other state draws nothing. */
function IndexFacts({ status }: { status: VectorSearchStatus }) {
  if (status.method !== "hnsw" || status.state !== "ready") return null;
  const said: string[] = [];
  if (status.serving && typeof status.checked_recall === "number")
    said.push(
      `Checked on 30 of this namespace's own chunks: ${Math.round(status.checked_recall * 300)} of 300 true results found.`,
    );
  if (status.serving) {
    const counted = COUNTED_BY[status.memory_counted_by ?? ""] ?? "";
    said.push(
      `The index takes ${size(status.index_bytes ?? 0)} on disk and ${size(status.memory_bytes ?? 0)} of ClickHouse memory${counted}.`,
    );
  }
  const parts: { text: string; time?: string | null }[] = [];
  if (status.embedding_model && typeof status.embedding_dim === "number" && status.embedding_dim > 0) {
    parts.push({ text: modelPart(status.embedding_model, status.embedding_dim) });
  }
  // `ListTime` draws nothing for a time it cannot read, so its lead-in takes the same test.
  if (parseChTime(status.built_at)) parts.push({ text: BUILT, time: status.built_at });
  if (parseChTime(status.verified_at)) parts.push({ text: LAST_VERIFIED, time: status.verified_at });
  if (typeof status.parts === "number") parts.push({ text: partsPart(status.parts) });
  if (typeof status.dead_share === "number") parts.push({ text: deadRowsPart(status.dead_share) });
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

/** Each ClickHouse replica of an index searches can read, and whether it has loaded the
 *  graphs: searches use them only once every replica has. An answer with no replicas draws
 *  nothing. */
function ReplicaLines({ status }: { status: VectorSearchStatus }) {
  const replicas = status.replicas ?? [];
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
            "not loaded yet, searches use the scan"
          )}
        </li>
      ))}
    </ul>
  );
}

/** Each class's default method, read-only here: a deployment setting, which a platform
 *  admin changes on Deployment settings, a page only a platform admin opens. */
function ClassDefaults({ defaults }: { defaults: VectorClassDefault[] }) {
  const platform = hasPlatformAdminClaim(useStore((s) => s.whoami));
  const home = useStore((s) => s.identity?.namespace ?? "");
  if (defaults.length === 0) return null;
  return (
    <ul className="m-0 list-none space-y-0.5 p-0 text-xs text-text-muted" aria-label="Class defaults">
      {defaults.map((d) => {
        const name = CLASS_LABEL[d.vector_class].toLowerCase();
        return (
          <li key={d.vector_class}>
            Default for {name}: {METHOD_LABEL[d.method]}, a deployment setting
            {platform && (
              <>
                {" · "}
                <PageLink
                  view="admin:settings"
                  query={{ q: `vector_method_default_${d.vector_class}` }}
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

/** The documents class's table: one row a scope, with its configured and serving methods
 *  and its state, and a Change button only for a caller who may change it. */
function DocumentsTable({ status, onChange }: { status: VectorSearchStatus; onChange: (() => void) | null }) {
  const captionId = useId();
  const change = onChange
    ? [
        {
          label: (
            <Button
              type="secondary"
              htmlType="button"
              aria-label={`Change method: ${CLASS}, ${SCOPE}`}
              onClick={onChange}
            >
              Change
            </Button>
          ),
        },
      ]
    : [];
  return (
    <div className="min-w-0 space-y-1">
      <p id={captionId} className="m-0 text-sm font-medium text-text">
        {CLASS}
      </p>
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
        rows={[
          {
            id: "documents/",
            items: [
              { label: SCOPE },
              { label: DOCUMENT_METHOD_LABEL[status.method] },
              { label: `Serving ${servingText(status)}` },
              { label: <StateCell status={status} />, overflowMode: "wrap" },
              ...change,
            ],
          },
        ]}
      />
      <IndexFacts status={status} />
      <ReplicaLines status={status} />
    </div>
  );
}

/** What a namespace with no document chunks of the embedding model searches use says. */
const noDocuments = (model: string | undefined) =>
  model ? `This namespace holds no documents embedded with ${model} yet.` : "This namespace holds no documents yet.";

/** What the status read answered: null while it is out, "absent" from a server that does
 *  not serve the operation, else the status or the failure. */
type Read = { status: VectorSearchStatus } | { error: unknown } | "absent" | null;

/** A status the server refused: a refusal in its own words (a collection the caller cannot
 *  reach reads the same whether or not it exists), any other failure with Retry. */
function StatusError({ error, retry }: { error: unknown; retry: () => void }) {
  if (error instanceof ApiError && (error.status === 403 || error.status === 404))
    return <p className="m-0 text-sm text-text-muted">{error.serverMessage || error.message}</p>;
  return <ListState kind="error" things="the vector search methods" error={error} onRetry={retry} />;
}

/** A namespace's vector search methods, in its settings or a collection's (`namespace` is
 *  then its `col-` address): each class's default, read-only, and a table of the documents
 *  class's scope with its configured and serving methods and its state. A caller who may
 *  change the method gets a Change button, which opens the dialog that shows the change's
 *  dry run before anything is sent; `readOnly` (the settings below admin) and any caller the
 *  set is refused to get the rows alone. A server that does not serve the operation shows
 *  `empty`. */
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
  const [changing, setChanging] = useState(false);
  // The live region's sentence: a phase that moved, never a figure.
  const [said, setSaid] = useState("");
  // The newest call's number: an answer to an earlier one never replaces a later one's.
  const calls = useRef(0);
  const shown = useRef<Phase | null>(null);

  const take = (call: number, status: VectorSearchStatus) => {
    if (call !== calls.current) return;
    const phase = phaseOf(status);
    if (shown.current !== null && shown.current !== phase) setSaid(`${CLASS}, ${SCOPE}: ${PHASE_TEXT[phase]}`);
    shown.current = phase;
    setRead({ status });
  };

  useAbortableEffect(
    (signal, live) => {
      const call = ++calls.current;
      vectorSearchStatus({ org, namespace }, { signal })
        .then((status) => live() && take(call, status))
        .catch(
          (error) => live() && call === calls.current && setRead(isOpAbsentNotMissing(error) ? "absent" : { error }),
        );
    },
    [org, namespace, reads],
  );

  const status = read !== null && read !== "absent" && "status" in read ? read.status : null;
  useVisiblePoll(
    () => {
      const call = ++calls.current;
      // A read that fails keeps what the last one answered.
      vectorSearchStatus({ org, namespace })
        .then((s) => take(call, s))
        .catch(() => undefined);
    },
    POLL_MS,
    status !== null && moving(phaseOf(status)),
  );

  if (read === "absent") return empty;
  if (read === null)
    return (
      <LoadingSkeleton label="Loading the vector search methods" className="space-y-2">
        <Skeleton className="h-3 w-56" />
        <Skeleton className="h-20 w-full" />
      </LoadingSkeleton>
    );
  if (!status) return "error" in read ? <StatusError error={read.error} retry={() => setReads((n) => n + 1)} /> : null;

  // `chunks_live` counts the live document chunks of the embedding model searches use: a
  // namespace of memories alone, or of chunks of an earlier model, counts none.
  const holdsNone = status.chunks_live === 0 && status.method !== "hnsw";
  return (
    <div className="min-w-0 space-y-3">
      <ClassDefaults defaults={status.class_defaults ?? []} />
      {holdsNone ? (
        <ListState kind="empty" icon="database" title={noDocuments(status.embedding_model)} />
      ) : (
        <DocumentsTable status={status} onChange={canChange ? () => setChanging(true) : null} />
      )}
      <p role="status" className="sr-only">
        {said}
      </p>
      {changing && (
        <Suspense fallback={null}>
          <VectorSearchChangeDialog
            id={{ org, namespace }}
            status={status}
            onClose={(changed) => {
              setChanging(false);
              if (changed) setReads((n) => n + 1);
            }}
          />
        </Suspense>
      )}
    </div>
  );
}
