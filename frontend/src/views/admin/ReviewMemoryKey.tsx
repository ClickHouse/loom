import { useEffect, useRef, useState } from "react";
import { Link } from "@clickhouse/click-ui/Link";
import { getMemoryById } from "../../api";
import { toast, toastError } from "../../components/Toast";
import { useMounted } from "../../lib/hooks";
import type { ListedOriginal } from "../../lib/place";
import { matchesMemoryId, sameMemoryOwner } from "../../lib/useMemoryById";
import { useIdentity, useStore } from "../../lib/state";
import { queueReadSignal } from "./queueReadSignal";

// Only the last memory chosen on this visit can open the inspector.
export function useMemoryLookup(active = true) {
  const { org, namespace } = useIdentity();
  const lookup = useRef<AbortController | null>(null);
  useEffect(() => () => lookup.current?.abort(), [org, namespace, active]);
  return () => {
    lookup.current?.abort();
    lookup.current = new AbortController();
    return lookup.current.signal;
  };
}

/** A key can belong to several writers. Resolve the exact identity on demand. */
export function MemoryKey({
  focusKey,
  memoryId,
  memKey,
  agent,
  userId,
  listedOriginal,
  beginLookup,
  kind,
  primary,
  includeId,
}: {
  focusKey?: string;
  primary?: boolean;
  includeId?: boolean;
  kind?: "retired" | "replacement";
  memoryId: string;
  memKey?: string;
  /** The writer from the list, including an unnamed writer. */
  agent?: string;
  /** A merge preview fixes the user, but may span several sessions. */
  userId?: string;
  listedOriginal?: ListedOriginal;
  beginLookup: () => AbortSignal;
}) {
  const { org, namespace } = useIdentity();
  const inspect = useStore((s) => s.inspect);
  const mounted = useMounted();
  const [opening, setOpening] = useState(false);
  const label =
    memKey === undefined
      ? `Related memory ${memoryId.slice(0, 12)}…`
      : !memKey.trim()
        ? memoryId
        : includeId
          ? `${memKey} · ${memoryId}`
          : memKey;
  const open = async () => {
    const signal = beginLookup();
    setOpening(true);
    try {
      const row = await getMemoryById(org, memoryId, {
        omit_high_value: true,
        signal: queueReadSignal(signal),
      });
      if (!mounted.current || signal.aborted) return;
      if (includeId && !row.found) {
        toast("This copy is no longer available. Check the other sources in this group.", "info");
        return;
      }
      if (!matchesMemoryId(row, namespace, memoryId, memKey)) {
        toast(
          memKey
            ? `Couldn't match this ID to one memory. In Memories, look up ${memKey} in this namespace and check the ID.`
            : `Couldn't match this ID to one memory. In Memories, check for ${memoryId} in this namespace.`,
          "error",
        );
        return;
      }
      if (
        (agent !== undefined && row.agent !== agent) ||
        (userId !== undefined && !sameMemoryOwner({ user_id: row.user_id }, { user_id: userId }))
      ) {
        toast("The writer changed. Refresh the list and compare the memories again.", "error");
        return;
      }
      inspect(row.memory_key, {
        memoryId,
        listedOriginal,
        agent: row.agent,
        userId: row.user_id,
        sessionId: row.session_id,
        namespace,
        exact: true,
      });
    } catch (e) {
      if (mounted.current && !signal.aborted) toastError("Couldn't open the memory", e, { read: true });
    } finally {
      if (mounted.current) setOpening(false);
    }
  };
  return (
    <Link
      component="button"
      type="button"
      size="sm"
      weight="mono"
      data-focus-key={focusKey}
      data-row-open={primary ? "" : undefined}
      aria-label={
        kind ? `Open ${kind} memory ${label}` : memKey !== undefined ? `Open memory ${label}` : `Open ${label}`
      }
      aria-disabled={opening || undefined}
      className="max-w-full break-all text-left underline"
      onClick={() => {
        if (!opening) void open();
      }}
    >
      {label}
    </Link>
  );
}
