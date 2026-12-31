import { useCallback, useRef, useState } from "react";
import type { MineRows } from "../api";
import type { NamespaceRoleRead } from "../lib/namespaceRole";
import { rolePerRow } from "../lib/role";
import { forgetUnreadRoles } from "../lib/sharedReads";
import { recoverMemberships } from "../lib/recoverMemberships";
import { retrySignInCheck } from "../lib/tokenElsewhere";
import { focusViewHeading } from "../lib/place";
import { useIdentity, useStore } from "../lib/state";
import { BusyButton } from "./ui/BusyButton";

/** A failed membership read can hide entire queues. Keep the current task open on retry. */
export function RetryNamespaceAccess({ read, namespace }: { read: NamespaceRoleRead; namespace: string }) {
  const { org } = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const [phase, setPhase] = useState<"ready" | "checking" | "failed">("ready");
  const button = useRef<HTMLButtonElement | null>(null);
  const attach = useCallback((node: HTMLButtonElement | null) => {
    if (!node && button.current === document.activeElement) focusViewHeading();
    button.current = node;
  }, []);
  const unreadRole = (rows: MineRows) =>
    rows.listUnread ||
    rows.reachUnread === namespace ||
    (!rows.token_roles_read &&
      (rows.denied?.has(namespace) ||
        (whoami &&
          rolePerRow(whoami) &&
          rows.some((r) => r.namespace === namespace && r.status === "active" && !r.added && !r.token_role))));
  if (
    !whoami ||
    !org ||
    !namespace ||
    (read.role !== null && read.role !== "none") ||
    (read.loading && phase === "ready") ||
    (read.rows && !unreadRole(read.rows))
  )
    return null;

  async function retry() {
    setPhase("checking");
    try {
      const checking = retrySignInCheck();
      if (checking) {
        await checking;
        setPhase(useStore.getState().myNamespaces ? "ready" : "failed");
        return;
      }
      forgetUnreadRoles(org);
      const rows = await recoverMemberships(org);
      setPhase(unreadRole(rows) ? "failed" : "ready");
    } catch {
      setPhase("failed");
    }
  }
  return (
    <div className="mb-3 flex flex-wrap items-center gap-2">
      <span className="text-sm text-text-muted wrap-anywhere" role="status">
        {phase === "checking"
          ? `Checking your access to ${namespace}…`
          : phase === "failed"
            ? `Loom still couldn't check your role in ${namespace}. Try again in a moment.`
            : `Some options are unavailable because Loom couldn't load your role in ${namespace}.`}
      </span>
      <BusyButton
        ref={attach}
        type="secondary"
        htmlType="button"
        busy={phase === "checking"}
        onClick={() => void retry()}
      >
        Retry access check
      </BusyButton>
    </div>
  );
}
