import { useState } from "react";
import { Alert } from "./ui/Alert";
import { Button } from "@clickhouse/click-ui/Button";
import { cancelNamespaceRequest, type MyNamespaceEntry } from "../api";
import { invalidateShared } from "../lib/sharedReads";
import { toast, toastError } from "./Toast";
import { confirmAction } from "./ConfirmDialog";
import { IconButton } from "./IconButton";
import { relativeTime } from "../lib/format";

/** The pending request `PendingRequestBanner` found on the namespace in use: who it waits on,
 *  so the "I can't write" 403 isn't mysterious, with Withdraw and Dismiss. */
export function PendingRequestNotice({
  org,
  entry,
  onWithdrawn,
}: {
  org: string;
  entry: MyNamespaceEntry;
  onWithdrawn: () => void;
}) {
  const [dismissed, setDismissed] = useState(false);
  const [cancelling, setCancelling] = useState(false);

  if (dismissed) return null;

  const requested = entry.pending_role || entry.role;
  // A member's request waits beside the role they hold; a pending row is the request itself.
  const held = entry.status !== "pending";
  const admins = entry.pending_admins || [];
  const since = entry.pending_since || entry.joined_at;

  const onCancel = async () => {
    if (
      !(await confirmAction({
        title: `Withdraw your ${requested} request on ${entry.namespace}?`,
        message: held
          ? "Keeps your current access; the request just leaves the admin queue."
          : "The admins stop seeing it. You can ask again any time.",
        confirmLabel: "Withdraw",
      }))
    )
      return;
    setCancelling(true);
    try {
      await cancelNamespaceRequest(org, entry.namespace);
      toast(`Withdrew ${requested} request on ${entry.namespace}`, "ok");
      // The shared list_mine read still holds the request: a switch back would show it again.
      invalidateShared("mine:");
      onWithdrawn();
    } catch (e) {
      toastError("Cancel failed", e);
    } finally {
      setCancelling(false);
    }
  };

  return (
    <div className="px-6 xl:px-8 mt-4 relative">
      <Alert
        state="warning"
        size="medium"
        customIcon="clock"
        text={
          <div className="pr-8">
            <p>
              Your <strong>{requested}</strong> request on <span className="font-mono">{entry.namespace}</span> is
              awaiting approval.{" "}
              {held
                ? `You keep your ${entry.role} access meanwhile.`
                : "You have no access to it until an admin approves."}
            </p>
            {admins.length > 0 && (
              <p className="text-xs mt-1">
                Admins who can approve:{" "}
                {admins
                  .map((a) => (
                    <span key={a} className="font-mono">
                      {a}
                    </span>
                  ))
                  .reduce<React.ReactNode[]>((acc, el, i) => {
                    if (i > 0) acc.push(<span key={`sep-${i}`}>, </span>);
                    acc.push(el);
                    return acc;
                  }, [])}
                {since && <> · requested {relativeTime(since)}</>}
              </p>
            )}
            <div className="mt-2">
              <Button type="secondary" htmlType="button" onClick={onCancel} loading={cancelling}>
                Withdraw request
              </Button>
            </div>
          </div>
        }
      />
      <IconButton
        icon="cross"
        size="sm"
        label="Dismiss"
        onClick={() => setDismissed(true)}
        className="absolute top-2 right-8 xl:right-10"
      />
    </div>
  );
}
