// The line and actions under a deleted or expired memory in Memories → Recently deleted. A
// decision the cascade deleted for good (its document was removed for privacy) offers
// nothing; one it retired with its document offers that document's restore, which brings
// the decision back with it, before a restore of the decision alone. A row whose text is
// refused (the list or its trace says so, or the server refused its restore) says that,
// drops the document's restore, which would not bring it back either, and keeps its own
// Restore in place, unavailable with that reason.
import { Button } from "@clickhouse/click-ui/Button";
import { useEffect, useState } from "react";
import {
  type Identity,
  type KnowledgeEntry,
  listKnowledge,
  listMemories,
  type MemoryListEntry,
  restoreKnowledge,
} from "../../api";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError, toastErrorLine } from "../../components/Toast";
import { Unavailable } from "../../components/ui";
import { ListTime } from "../../components/ui/ListTime";
import { bringBack } from "../../lib/bringBack";
import {
  cascadeKind,
  documentsOfDecisions,
  labelOf,
  newerThanRestoreWindow,
  purgedText,
  restoreToast,
} from "../../lib/deletedDocuments";
import {
  deleteRefusedText,
  REFUSED_LINE,
  RESTORE_REFUSED,
  restoreRefused,
  restoreRefusedText,
  UNLESS_REFUSED,
} from "../../lib/deletedMemories";
import { restoreText, utcDate } from "../../lib/format";
import { rowIdOf } from "../../lib/memoriesSearch";

type Place = { org: string; namespace: string; agent: string };

// The deleted documents one read asks for, and the reads at most: a decision of a deletion
// older than the restore window cannot come back, so the pages stop there.
const DELETED_READ = 500;
const DELETED_READS_MAX = 4;
// The retired decisions one read of a cascade's trace asks for: as many as Recently deleted
// lists, with the shortest preview a list serves, since the read wants their ids.
const RETIRED_READ = 500;
const ID_READ_PREVIEW = 40;

export const PRIVACY_LINE = "Deleted for good because its source document was removed for privacy";
export const RETIRED_LINE = "Retired because its source document was deleted";
const DECISION_ONLY_CONFIRM = {
  title: "Restore this decision?",
  message:
    "Its source document is still deleted, so it will be kept as a decision a person chose to keep and marked 'Source gone'.",
  confirmLabel: "Restore",
};

/** The deleted document each restorable decision id maps to, read once while `enabled`
 *  (the person may restore and a cascade-retired decision is listed): null until read, and
 *  empty when the read failed or the server does not know `deleted_only`. */
export function useDocumentsOfDecisions(
  org: string,
  namespace: string,
  enabled: boolean,
  version: number,
): Map<string, KnowledgeEntry> | null {
  const [docs, setDocs] = useState<Map<string, KnowledgeEntry> | null>(null);
  useEffect(() => {
    if (!enabled) {
      setDocs(null);
      return;
    }
    const ctrl = new AbortController();
    void (async () => {
      const rows: KnowledgeEntry[] = [];
      let cursor: string | undefined;
      try {
        for (let read = 0; read < DELETED_READS_MAX; read++) {
          const r = await listKnowledge(
            { org, namespace },
            { deletedOnly: true, limit: DELETED_READ, cursor, signal: ctrl.signal },
          );
          if (r.ignored_args?.includes("deleted_only")) break;
          rows.push(...r.rows);
          if (!r.next_cursor || !newerThanRestoreWindow(rows)) break;
          cursor = r.next_cursor;
        }
      } catch {
        // Unread: every decision keeps the restore of the decision alone.
      }
      if (!ctrl.signal.aborted) setDocs(documentsOfDecisions(rows));
    })();
    return () => ctrl.abort();
  }, [org, namespace, enabled, version]);
  return docs;
}

/** The memory id of each decision the cascade retired under one of `traces`, by its row id
 *  (`rowIdOf`), read with the list's `identity` while `enabled`: null until read. A replica a
 *  release behind refuses `memory_id` by name, so no list of the page names it and this
 *  read, which names no field, reads it apart: once `WITH_RESTORE_FIELDS` names it, this hook
 *  and the footer's `memoryId` go. A replica that answers no id, or a failed read, leaves
 *  each decision its own restore. */
export function useRetiredDecisionIds(
  identity: Identity,
  traces: readonly string[],
  enabled: boolean,
  version: number,
): Map<string, string> | null {
  const [ids, setIds] = useState<Map<string, string> | null>(null);
  const asked = traces.join("\n");
  useEffect(() => {
    if (!enabled || !asked) {
      setIds(null);
      return;
    }
    const ctrl = new AbortController();
    void (async () => {
      const out = new Map<string, string>();
      try {
        for (const trace of asked.split("\n")) {
          const r = await listMemories(identity, RETIRED_READ, {
            include_tombstoned: true,
            deletedOnly: true,
            source_trace: trace,
            previewChars: ID_READ_PREVIEW,
            signal: ctrl.signal,
          });
          for (const e of r.entries) if (e.memory_id) out.set(rowIdOf(identity.namespace, e), e.memory_id);
        }
      } catch {
        // Unread: the ids read before the failure still map their decisions.
      }
      if (!ctrl.signal.aborted) setIds(out);
    })();
    return () => ctrl.abort();
  }, [identity, asked, enabled, version]);
  return ids;
}

export function DeletedMemoryFooter({
  entry,
  place,
  restoreReason,
  restores = true,
  docs,
  memoryId,
  onRestored,
}: {
  entry: MemoryListEntry;
  place: Place;
  /** Why the person may not restore here; null when they may. */
  restoreReason: string | null;
  /** False on a repository's trunk, whose review restores nothing: the line alone. */
  restores?: boolean;
  /** The deleted document of each restorable decision id; null while unread. */
  docs: Map<string, KnowledgeEntry> | null;
  /** The row's memory id, which the list does not name (`useRetiredDecisionIds`). */
  memoryId?: string;
  onRestored: () => void;
}) {
  const kind = cascadeKind(entry.source_trace);
  // The list marks a row whose restore would be refused (`restore_refused`). A server a
  // release behind sends no mark, and neither does a row the list did not check: there the
  // trace tells for a delete of one version, and a restore the server refused for any
  // other. That refusal is held by the entry's version: the list keys a row without it, so
  // a key written and removed again reaches this footer as another version, and is judged
  // anew.
  const version = entry.version_text ?? String(entry.version);
  const [refusedVersion, setRefusedVersion] = useState<string | null>(null);
  const refused = entry.restore_refused || refusedVersion === version || deleteRefusedText(entry.source_trace);
  // The cascade leaves a decision whose text is refused deleted when its document comes
  // back, so a refused row maps to no document.
  const id = memoryId || entry.memory_id;
  const doc = !refused && kind === "retired" && id ? (docs?.get(id) ?? null) : null;

  const restoreDecision = async (confirmFirst: boolean) => {
    if (confirmFirst && !(await confirmAction(DECISION_ONLY_CONFIRM))) return;
    let r: Awaited<ReturnType<typeof bringBack>>;
    try {
      // The place carries only (org, namespace, agent): user_id and session_id ride beside
      // the key.
      r = await bringBack(
        { ...place, agent: entry.agent || "-" },
        entry.memory_key,
        { user_id: entry.user_id || "-", session_id: entry.session_id || "-" },
        entry.expired,
      );
    } catch (e) {
      if (restoreRefused(e)) {
        setRefusedVersion(version);
        toastErrorLine(restoreRefusedText(entry.memory_key), e);
      } else toastError("Restore failed", e);
      return;
    }
    if (r.restored) {
      toast(`Restored ${entry.memory_key}`, "ok");
      onRestored();
    } else if (r.expired) {
      toast("Outside the 14-day grace window — can't restore", "error");
    } else {
      toast("Nothing to restore", "info");
    }
  };

  const restoreDocument = async (d: KnowledgeEntry) => {
    const label = labelOf(d);
    const ok = await confirmAction({
      title: `Restore ${label}?`,
      message:
        "The document comes back, and with it the decisions retired with it in the last 14 days, this one included.",
      confirmLabel: "Restore document",
    });
    if (!ok) return;
    try {
      const r = await restoreKnowledge({ org: place.org, namespace: place.namespace }, d.source_uri);
      if (r.restored) toast(restoreToast(label, r), "ok");
      else if (r.reason === "purged") toast(purgedText(label, r.purge_cause, r.purged_at), "info");
      else toast(`${label} was not restored.`, "info");
      onRestored();
    } catch (e) {
      toastError("Restore failed", e);
    }
  };

  if (kind === "privacy") {
    return (
      <div className="mt-1 py-1 text-xs text-text-muted" data-testid="deleted-for-privacy">
        {PRIVACY_LINE}
      </div>
    );
  }
  const line = refused
    ? null
    : doc
      ? `Retired because its source document ${labelOf(doc)} was deleted. Restoring the document${
          doc.decisions_restorable_until ? ` by ${utcDate(doc.decisions_restorable_until)}` : ""
        } brings this decision back with it.`
      : kind === "retired"
        ? RETIRED_LINE
        : null;
  return (
    <div className="mt-1 flex items-center justify-between gap-2 py-1 text-xs text-text-muted">
      <span>
        {line ?? (
          <>
            {entry.tombstoned_at ? (
              <>
                Deleted <ListTime time={entry.tombstoned_at} quiet />
              </>
            ) : (
              "Expired"
            )}{" "}
            ·{" "}
            {refused ? (
              REFUSED_LINE
            ) : (
              <>
                {restoreText(entry.tombstoned_at || entry.expires_at)}
                {entry.tombstoned_at && UNLESS_REFUSED}
              </>
            )}
          </>
        )}
      </span>
      {restores && (
        <span className="flex shrink-0 items-center gap-1">
          {doc && (
            <Unavailable reason={restoreReason}>
              <Button
                type="secondary"
                htmlType="button"
                className="list-row-control"
                onClick={(ev) => {
                  ev.stopPropagation();
                  void restoreDocument(doc);
                }}
              >
                Restore its document…
              </Button>
            </Unavailable>
          )}
          {/* A refused Restore stays where it is: the refusal comes while it holds the
              focus, and Unavailable does not remount it. */}
          <Unavailable reason={refused ? RESTORE_REFUSED : restoreReason}>
            <Button
              type="empty"
              htmlType="button"
              className="list-row-control"
              onClick={(ev) => {
                ev.stopPropagation();
                void restoreDecision(kind === "retired");
              }}
            >
              {doc ? "Restore this decision only…" : kind === "retired" ? "Restore…" : "Restore"}
            </Button>
          </Unavailable>
        </span>
      )}
    </div>
  );
}
