import { act, cleanup, render } from "../test/rtl";
import { afterEach, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { PendingRequestBanner } from "./PendingRequestBanner";

// A notice module without the export renders nothing, not the error boundary. The
// stale-chunk reload (lib/staleChunk.ts) resolves the import to undefined itself, which
// `vi.mock` cannot return: the guard's `m?.` covers that, as Vite documents.

vi.mock("../lib/sharedReads", () => ({ sharedMine: vi.fn(), invalidateShared: vi.fn() }));
vi.mock("./PendingRequestNotice", () => ({ PendingRequestNotice: undefined }));

afterEach(() => cleanup());

it("shows nothing when the notice's module has no notice", async () => {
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
  // The read lands and is drawn, then the notice's import that drawing started lands.
  await act(async () => {
    await vi.mocked(sharedMine).mock.results.at(-1)?.value;
  });
  await act(() => vi.dynamicImportSettled());
  expect(sharedMine).toHaveBeenCalled();
  expect(container).toHaveTextContent(/^page$/);
});
