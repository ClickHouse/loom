import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  moveToTeam: vi.fn(),
  getNamespace: vi.fn(async () => null),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
import { getNamespace, moveToTeam, type NamespaceInfo } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { MoveToTeamDialog } from "./MoveToTeamDialog";

function mount() {
  const calls = { onClose: vi.fn(), onMoved: vi.fn(), onOpenTeam: vi.fn() };
  render(<MoveToTeamDialog org="dev" team="acme/app" memoryKey="coffee" {...calls} />);
  return calls;
}
const taken = (value: unknown, memory_id: string) =>
  new ApiError({
    status: 409,
    code: "KEY_TAKEN",
    detail: { private: { key: "coffee", value: "oat milk" }, team: { key: "coffee", value, memory_id } },
  });

describe("MoveToTeamDialog", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("says who will read the note, then moves it", async () => {
    vi.mocked(moveToTeam).mockResolvedValue({ moved: true, memory_key: "coffee" });
    const { onMoved } = mount();
    expect(
      screen.getByText(
        "Everyone who can read acme/app will see this note, with your name and its date. It stops being private.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    await waitFor(() => expect(onMoved).toHaveBeenCalledWith("coffee"));
    expect(moveToTeam).toHaveBeenCalledWith("dev", "acme/app", "coffee", undefined);
    expect(toast).toHaveBeenCalledWith("Moved to acme/app.", "ok");
  });

  it("keeps the note private when a direct move needs admin review", async () => {
    vi.mocked(getNamespace).mockResolvedValueOnce({
      writer_proposals: "required",
      writer_proposals_exempt: false,
    } as NamespaceInfo);
    mount();
    expect(await screen.findByText(/Your note stays private/)).toBeVisible();
    const move = screen.getByRole("button", { name: "Move" });
    expect(move).toBeDisabled();
    await userEvent.click(move);
    expect(moveToTeam).not.toHaveBeenCalled();
  });

  // Fails when a taken key leaves the person without the team's text, another key, or a way
  // to the team's memory.
  it("key taken offers both ways", async () => {
    vi.mocked(moveToTeam)
      .mockRejectedValueOnce(taken("black, no sugar", "m1"))
      .mockResolvedValueOnce({ moved: true, memory_key: "office/preferences/coffee-mine" });
    const { onMoved, onOpenTeam } = mount();
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("acme/app already has another memory under coffee");
    expect(screen.getByText("oat milk")).toBeInTheDocument();
    expect(screen.getByText("black, no sugar")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Open the team's memory" }));
    expect(onOpenTeam).toHaveBeenCalledWith("coffee");

    expect(screen.getByRole("button", { name: "Rename" })).toBeDisabled();
    await userEvent.type(screen.getByLabelText("New key for your note"), "office/preferences/coffee-mine");
    await userEvent.click(screen.getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(onMoved).toHaveBeenCalledWith("office/preferences/coffee-mine"));
    expect(vi.mocked(moveToTeam).mock.calls[1]).toEqual([
      "dev",
      "acme/app",
      "coffee",
      "office/preferences/coffee-mine",
    ]);
  });

  // Fails when two equal texts leave the person without the reason the note stayed.
  it("says why the same text is no reason to move", async () => {
    vi.mocked(moveToTeam).mockRejectedValue(taken("oat milk", "m1"));
    mount();
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Its text is the same, but it applies to another");
  });

  it("does not show a team's text the server withholds", async () => {
    vi.mocked(moveToTeam).mockRejectedValue(taken(null, ""));
    mount();
    await userEvent.click(screen.getByRole("button", { name: "Move" }));
    expect(await screen.findByText("Its text is not shown here.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open the team's memory" })).toBeNull();
  });
});
