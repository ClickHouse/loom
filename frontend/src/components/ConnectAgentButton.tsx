import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";

// The dialog loads on the first press: an empty page carries only the button.
const ConnectAgentDialog = lazy(() => import("./ConnectAgentDialog").then((m) => ({ default: m.ConnectAgentDialog })));

/**
 * ConnectAgentButton — "Connect an agent" and the dialog it opens (`ConnectAgentDialog`):
 * one line in an empty state. Closing returns focus here: `ui/Modal` hands it back to the
 * control that opened it.
 */
export function ConnectAgentButton({
  type = "secondary",
  ...props
}: {
  type?: "primary" | "secondary";
  repository?: string;
  onMinted?: () => void;
}) {
  const [open, setOpen] = useState<boolean>();
  // Mounted from the first press on, so a close runs through the dialog rather than unmounting it.
  return (
    <>
      <Button type={type} htmlType="button" onClick={() => setOpen(true)}>
        Connect an agent
      </Button>
      {open !== undefined && (
        <Suspense fallback={null}>
          <ConnectAgentDialog open={open} onOpenChange={setOpen} {...props} />
        </Suspense>
      )}
    </>
  );
}
