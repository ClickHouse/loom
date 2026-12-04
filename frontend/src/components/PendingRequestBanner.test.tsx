import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { PendingRequestBanner } from "./PendingRequestBanner";

// The banner reads list_mine at boot; the notice's code loads only for a request that waits.

vi.mock("../lib/sharedReads", () => ({ sharedMine: vi.fn() }));

const pending = { namespace: "alerts", role: "viewer", pending_role: "writer", status: "active" } as MyNamespaceEntry;

beforeEach(() => {
  vi.mocked(sharedMine).mockReset();
  useStore.setState({ identity: { org: "dev", namespace: "alerts", agent: "loom-ui" } });
});
afterEach(() => cleanup());

describe("PendingRequestBanner", () => {
  it("shows the request waiting on the namespace in use, until dismissed", async () => {
    vi.mocked(sharedMine).mockResolvedValue([pending]);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    expect(await screen.findByRole("button", { name: "Withdraw request" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("button", { name: "Withdraw request" })).toBeNull();
  });

  it("shows nothing without a request on the namespace in use", async () => {
    vi.mocked(sharedMine).mockResolvedValue([{ ...pending, namespace: "other" }]);
    const { container } = render(<PendingRequestBanner />);
    await waitFor(() => expect(sharedMine).toHaveBeenCalledWith("dev"));
    expect(container).toBeEmptyDOMElement();
  });
});
