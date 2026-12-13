import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import type { AnchorOut, AnchorWarningOut, DocumentAnchors } from "../../api/knowledge";
import { documentAnchors } from "../../api/livingDocs";
import { docsText, type DocsTextKey, shortCommit } from "../../lib/docsText";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { stateWord } from "../../lib/trust";
import { Loading } from "../ui";
import { FoldedPanel } from "./FoldedPanel";

const OFF_BY: Record<string, DocsTextKey> = {
  repository: "ui.covers.off_by.repository",
  excluded_path: "ui.covers.off_by.excluded_path",
  namespace: "ui.covers.off_by.namespace",
  document: "ui.covers.off_by.document",
  frontmatter: "ui.covers.off_by.frontmatter",
};

/** What the anchor resolved to, for a caller who reads the repository: `path#name:start-end`,
 *  or the path of a file or glob. Never drawn from blanked details. */
export function resolvedPlace(a: AnchorOut): string {
  if (!a.code_details) return docsText("ui.covers.hidden");
  if (!a.path) return "";
  const name = a.name ? `#${a.name}` : "";
  const lines = a.start_line ? `:${a.start_line}-${a.end_line || a.start_line}` : "";
  return `${a.path}${name}${lines}`;
}

/** Whether the anchor follows code changes, and if not why it only says what it covers. */
export function trackingLine(a: AnchorOut, automatic: DocumentAnchors["automatic"]): string {
  if (a.tracks) return a.anchored_commit ? docsText("ui.covers.tracks", { c: shortCommit(a.anchored_commit) }) : "";
  if (a.coverage_only === "glob") return docsText("ui.covers.glob");
  if (a.coverage_only === "file_no_names") return docsText("ui.covers.file_no_names");
  if (a.coverage_only !== "auto_off") return "";
  const offBy = automatic?.off_by ?? "";
  if (offBy === "excluded_path") return docsText("ui.covers.excluded");
  return docsText("ui.covers.auto_off", { off_by: OFF_BY[offBy] ? docsText(OFF_BY[offBy]) : offBy });
}

const warningLine = (w: AnchorWarningOut) => w.text || [w.code, w.declared].filter(Boolean).join(": ");

function AnchorRow({ anchor, automatic }: { anchor: AnchorOut; automatic: DocumentAnchors["automatic"] }) {
  const place = resolvedPlace(anchor);
  const tracking = trackingLine(anchor, automatic);
  return (
    <li className="space-y-0.5 border-b border-border py-2 last:border-b-0">
      <div className="flex flex-wrap items-center gap-2">
        <Badge text={docsText(`ui.channel.${anchor.channel}`)} state="neutral" size="sm" />
        <code className="text-text">{anchor.declared}</code>
        <span className="text-text-muted">{stateWord(anchor.state)}</span>
      </div>
      {anchor.section && <p className="m-0 text-text-muted">{anchor.section}</p>}
      {place && <p className={`m-0 text-text-muted ${anchor.code_details ? "font-mono" : ""}`}>{place}</p>}
      {tracking && <p className="m-0 text-text-muted">{tracking}</p>}
    </li>
  );
}

type Read = DocumentAnchors | { error: unknown } | null;

function Covers({ place, sourceUri }: CoversPanelProps) {
  const [read, setRead] = useState<Read>(null);
  useAbortableEffect(
    async (signal, live) => {
      try {
        const answer = await documentAnchors(place, sourceUri, { signal });
        if (live()) setRead(answer);
      } catch (error) {
        if (live()) setRead({ error });
      }
    },
    [place.org, place.namespace, sourceUri],
  );
  if (read === null) return <Loading label={docsText("ui.covers.title")} className="h-12" />;
  if ("error" in read) return <p className="m-0 text-xs text-danger">{errorLine(read.error)}</p>;
  // A server that serves no anchors says nothing of them, rather than "no anchors".
  if (!read.found || read.document_anchors === undefined) return null;
  const anchors = [...(read.sections ?? []).flatMap((s) => s.anchors ?? []), ...(read.document_anchors ?? [])];
  const warnings = read.anchor_warnings ?? [];
  return (
    <div className="space-y-2 text-xs">
      {read.anchors_current === false && <p className="m-0 text-text-muted">{docsText("ui.covers.updating")}</p>}
      {anchors.length === 0 ? (
        <p className="m-0 text-text-muted">{docsText("ui.covers.empty")}</p>
      ) : (
        <ul className="m-0 list-none p-0">
          {anchors.map((a) => (
            <AnchorRow key={a.anchor_key} anchor={a} automatic={read.automatic} />
          ))}
        </ul>
      )}
      {warnings.length > 0 && (
        <>
          <h4 className="m-0 text-xs font-semibold text-text">{docsText("ui.covers.warnings")}</h4>
          <ul className="m-0 list-disc space-y-1 pl-5">
            {warnings.map((w) => (
              <li key={`${w.code}:${w.section ?? ""}:${w.declared ?? ""}`}>{warningLine(w)}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

export interface CoversPanelProps {
  place: { org: string; namespace: string };
  sourceUri: string;
}

/** The code the document says it describes: each anchor with its channel, what it resolved
 *  to (for a reader of the repository), its state and whether it tracks code changes; the
 *  anchor warnings; and, with no anchor, how to give it one. Read on first open. */
export function CoversPanel(props: CoversPanelProps) {
  return (
    <FoldedPanel name="document_covers" label={docsText("ui.covers.title")}>
      {() => <Covers {...props} />}
    </FoldedPanel>
  );
}
