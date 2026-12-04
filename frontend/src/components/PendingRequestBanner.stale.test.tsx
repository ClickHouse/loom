import { cleanup, render, waitFor } from "../test/rtl";
import { afterEach, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { PendingRequestBanner } from "./PendingRequestBanner";

// The stale-chunk reload (lib/staleChunk.ts) resolves a failed import to a module without
// the notice: the banner then shows nothing, not the error boundary.

vi.mock("../lib/sharedReads", () => ({ sharedMine: vi.fn(), invalidateShared: vi.fn() }));
vi.mock("./PendingRequestNotice", () => ({ PendingRequestNotice: undefined }));

afterEach(() => cleanup());

it("shows nothing when the notice's chunk resolves to nothing", async () => {
  const pending = { namespace: "alerts", role: "viewer", pending_role: "writer" } as MyNamespaceEntry;
  vi.mocked(sharedMine).mockResolvedValue([pending]);
  useStore.setState({ identity: { org: "dev", namespace: "alerts", agent: "loom-ui" } });
  // A render error would unmount the whole tree, the page beside the banner with it.
  const { container } = render(
    <>
      <p>page</p>
      <PendingRequestBanner />
    </>,
  );
  await waitFor(() => expect(sharedMine).toHaveBeenCalled());
  await new Promise((r) => setTimeout(r, 50));
  expect(container).toHaveTextContent(/^page$/);
});
