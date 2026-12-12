// What a write refused by a required regression suite (409 `CHECKS_REQUIRED`) shows beside
// the form that sent it: the held key or document address, the suite, its state and the
// content hash results are recorded under. Every value shown is the refusal's; the notice
// reads nothing more.
import type { MouseEvent } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { docsUrl } from "../lib/docsLinks";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isModifiedClick } from "../lib/graphLink";
import { isRecord } from "../lib/guards";
import { navigationHref, useStore } from "../lib/state";
import { heldWords } from "../views/admin/ProposalChecksCell";
import { CopyButton } from "./CopyButton";
import { Alert } from "./ui/Alert";
import { ExternalLink } from "./ui/ExternalLink";

/** The first key or document a refusal holds, as `server/core/errors.py::ChecksRequiredError`
 *  serves it. */
export interface SuiteHold {
  /** "" for a held document. */
  memoryKey: string;
  /** The held document's address; "" for a memory key. */
  sourceUri: string;
  suite: string;
  revision: number;
  /** "" for a token narrowed below the namespace, which is served no state. */
  state: string;
  /** The deciding set's cases; null when the refusal served none. */
  counts: { passed: number; failed: number; unavailable: number } | null;
  /** "" when the refusal served no hash: `message` then names the read that answers it. */
  contentSha256: string;
  /** Every key or document the write held, the first included. */
  total: number;
  /** The server's sentence. */
  message: string;
}

const text = (v: unknown): string => (typeof v === "string" ? v : "");

/** The hold a failed write answered with, or null for any other failure and for a refusal
 *  whose `held` list does not start with a held key or document: the caller then shows the
 *  error line. */
export function suiteHold(err: unknown): SuiteHold | null {
  if (!(err instanceof ApiError) || err.code !== "CHECKS_REQUIRED") return null;
  const { held, held_total: total } = err.detail;
  const first: unknown = Array.isArray(held) ? held[0] : null;
  if (!isRecord(first)) return null;
  const { memory_key, source_uri, suite, revision, state, passed, failed, unavailable, content_sha256 } = first;
  if (!(text(memory_key) || text(source_uri)) || !text(suite)) return null;
  const counted = typeof passed === "number" && typeof failed === "number" && typeof unavailable === "number";
  return {
    memoryKey: text(memory_key),
    sourceUri: text(source_uri),
    suite: text(suite),
    revision: typeof revision === "number" ? revision : 0,
    state: text(state),
    counts: counted ? { passed, failed, unavailable } : null,
    contentSha256: text(content_sha256),
    total: typeof total === "number" ? total : 1,
    message: err.serverMessage,
  };
}

const MONO = "break-all font-mono text-text";

/** The refusal beside its form. `admin`: the reader administers the namespace of the key or
 *  document, so the next act is theirs and the suite's page opens for them. `retry` names
 *  the form's act. */
export function SuiteHoldNotice({
  hold,
  admin,
  retry,
}: {
  hold: SuiteHold;
  admin: boolean;
  retry: "save" | "restore" | "add";
}) {
  const navigate = useStore((s) => s.navigate);
  const { suite, sourceUri } = hold;
  const words = heldWords({ state: hold.state, ...hold.counts });
  const more = hold.total - 1;
  const [one, many] = sourceUri ? ["document is", "documents are"] : ["key is", "keys are"];
  return (
    <Alert
      role="alert"
      state="warning"
      size="small"
      text={
        <div className="flex flex-col gap-1.5">
          <strong>Held by a required regression suite</strong>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className={MONO}>{sourceUri || hold.memoryKey}</span>
            <span>
              Suite <span className={MONO}>{suite}</span>, revision {fmtInt(hold.revision)}
            </span>
            {words && <Badge text={words.text} state={words.state} size="sm" ellipsisContent={false} />}
          </div>
          {hold.contentSha256 ? (
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span>Content hash</span>
              <span className={MONO}>{hold.contentSha256}</span>
              <CopyButton text={hold.contentSha256} label="Copy hash" className="shrink-0" />
            </div>
          ) : (
            <p className="m-0">{hold.message}</p>
          )}
          {more > 0 && (
            <p className="m-0">
              {fmtInt(more)} more {more === 1 ? one : many} held
            </p>
          )}
          {admin ? (
            // A div: Click UI draws the external link's icon as one.
            <div>
              {/* Results for a document are recorded with its address in place of a key. */}
              Record passing results for this hash{" "}
              {sourceUri ? "with knowledge.suites.submit_results (source_uri)" : "from a runner"}, then {retry} again.{" "}
              <Link
                href={navigationHref("admin:suites", { suite })}
                size="sm"
                onClick={(e: MouseEvent) => {
                  if (isModifiedClick(e)) return;
                  e.preventDefault();
                  navigate("admin:suites", { query: { suite } });
                }}
              >
                Open suite {suite}
              </Link>{" "}
              <ExternalLink href={docsUrl("features/regression-suites.md", "record-results-from-a-runner")} size="sm">
                How a runner records results
              </ExternalLink>
            </div>
          ) : (
            <p className="m-0">
              An administrator of the namespace records passing results for this hash. Then {retry} again.
            </p>
          )}
        </div>
      }
    />
  );
}
