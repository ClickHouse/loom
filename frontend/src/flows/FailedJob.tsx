import { Button } from "@clickhouse/click-ui/Button";
import { CopyButton } from "../components/CopyButton";
import { useNamespaceRole } from "../lib/namespaceRole";

/** What a namespace admin, or anyone else, does with a failed job: the line after its error. */
export function retryLine(ingestionId: string, namespace: string, admin: boolean): string {
  return admin
    ? `To retry later: loom call knowledge.ingest_retry --namespace ${namespace} ingestion_id=${ingestionId}`
    : `An admin of ${namespace} can retry it by its id.`;
}

/**
 * A failed ingest job's id with Copy, for every caller: no list keeps past jobs, and the
 * dialog's rows last only while it is open. A namespace admin also gets Retry
 * (`knowledge.ingest_retry`, when `onRetry` is given) and the command that retries it later;
 * anyone else the admin to hand the id to.
 */
export function FailedJob({
  ingestionId,
  namespace,
  onRetry,
  retrying = false,
}: {
  ingestionId: string;
  namespace: string;
  onRetry?: () => void;
  retrying?: boolean;
}) {
  // `knowledge.ingest_retry` needs admin on the namespace and administers no access: the
  // role read decides, the gate's own answer of no role included.
  const admin = useNamespaceRole(namespace) === "admin";
  return (
    <div className="flex flex-col items-start gap-1 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span>
          {"Job "}
          <code className="font-mono break-all">{ingestionId}</code>
        </span>
        <CopyButton text={ingestionId} label="Copy" ariaLabel={`Copy the job id ${ingestionId}`} />
        {admin && onRetry && (
          <Button type="secondary" htmlType="button" disabled={retrying} onClick={onRetry}>
            {retrying ? "Retrying…" : "Retry"}
          </Button>
        )}
      </div>
      <p className="m-0 text-text-muted">{retryLine(ingestionId, namespace, admin)}</p>
    </div>
  );
}
