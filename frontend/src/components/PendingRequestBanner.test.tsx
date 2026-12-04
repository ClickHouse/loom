import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cancelNamespaceRequest, type MyNamespaceEntry } from "../api";
import { invalidateShared, sharedMine } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { confirmAction } from "./ConfirmDialog";
import { PendingRequestBanner } from "./PendingRequestBanner";

// The banner reads list_mine at boot; the notice's code loads only for a request that waits.

vi.mock("../lib/sharedReads", () => ({ sharedMine: vi.fn(), invalidateShared: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  cancelNamespaceRequest: vi.fn(),
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn() }));

const pending = { namespace: "alerts", role: "viewer", pending_role: "writer", status: "active" } as MyNamespaceEntry;
const withdraw = () => screen.queryByRole("button", { name: "Withdraw request" });

/** Until the list read has landed and been drawn, and any notice import that drawing started
 *  has landed too: an empty banner is then a decision, not a pending load. */
async function settle(): Promise<void> {
  await act(async () => {
    await vi.mocked(sharedMine).mock.results.at(-1)?.value;
  });
  await act(() => vi.dynamicImportSettled());
}

beforeEach(() => {
  vi.mocked(sharedMine).mockReset();
  vi.mocked(invalidateShared).mockReset();
  useStore.setState({ identity: { org: "dev", namespace: "alerts", agent: "loom-ui" } });
});
afterEach(() => cleanup());

describe("PendingRequestBanner", () => {
  it("shows the request waiting on the namespace in use, until dismissed", async () => {
    vi.mocked(sharedMine).mockResolvedValue([pending]);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    await screen.findByRole("button", { name: "Withdraw request" });
    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(withdraw()).toBeNull();
  });

  it("keeps a dismiss for its namespace only", async () => {
    vi.mocked(sharedMine).mockResolvedValue([pending, { ...pending, namespace: "ops" }]);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    await user.click(await screen.findByRole("button", { name: "Dismiss" }));
    act(() => useStore.setState({ identity: { org: "dev", namespace: "ops", agent: "loom-ui" } }));
    expect(await screen.findByText(/request on/)).toHaveTextContent("request on ops");
  });

  it("withdraws the request, clears the notice and drops the shared list_mine read", async () => {
    vi.mocked(sharedMine).mockResolvedValue([pending]);
    vi.mocked(confirmAction).mockResolvedValue(true);
    vi.mocked(cancelNamespaceRequest).mockResolvedValue({} as never);
    const user = userEvent.setup();
    render(<PendingRequestBanner />);
    await user.click(await screen.findByRole("button", { name: "Withdraw request" }));
    await waitFor(() => expect(withdraw()).toBeNull());
    expect(cancelNamespaceRequest).toHaveBeenCalledWith("dev", "alerts");
    expect(invalidateShared).toHaveBeenCalledWith("mine:");
  });

  it("shows nothing without a request on the namespace in use", async () => {
    vi.mocked(sharedMine).mockResolvedValue([{ ...pending, namespace: "other" }]);
    const { container } = render(<PendingRequestBanner />);
    await settle();
    expect(sharedMine).toHaveBeenCalledWith("dev");
    expect(container).toBeEmptyDOMElement();
  });
});
