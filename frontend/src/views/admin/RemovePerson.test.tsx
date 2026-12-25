import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PersonRemoved } from "../../api/person";
import { ApiError } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { RemovePersonAction } from "./RemovePerson";

const api = vi.hoisted(() => ({ removePerson: vi.fn() }));
vi.mock("../../api/person", async (orig) => ({ ...(await orig<typeof import("../../api/person")>()), ...api }));

const answer = (over: Partial<PersonRemoved> = {}): PersonRemoved => ({
  org: "acme",
  subject: "kim",
  org_admin_revoked: false,
  subjects: ["kim"],
  sessions: 2,
  tokens: 1,
  grants_revoked: 3,
  released: ["kim"],
  erased_namespaces: ["kim"],
  erasure_ids: ["e-own"],
  memories_written_left: [{ namespace: "team-docs", memories: 4 }],
  memories_written_left_truncated: false,
  ...over,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const ask = async () => {
  await userEvent.click(screen.getByRole("button", { name: "Remove person: kim" }));
  return screen.findByRole("dialog", { name: "Remove kim" });
};

describe("RemovePersonAction", () => {
  it("removes the person once their name is typed, then names the erasures and what stays", async () => {
    api.removePerson.mockResolvedValue(answer());
    const onRemoved = vi.fn();
    const { container } = render(<RemovePersonAction org="acme" subject="kim" onRemoved={onRemoved} />);
    expect(await axeViolations(container)).toEqual([]);
    const dialog = await ask();
    const remove = within(dialog).getByRole("button", { name: "Remove person" });
    expect(remove).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
    fireEvent.click(remove);
    await waitFor(() => expect(api.removePerson).toHaveBeenCalledWith("acme", "kim", false));
    const shown = await screen.findByRole("dialog", { name: "kim removed" });
    expect(within(shown).getByText("e-own")).toBeInTheDocument();
    expect(within(shown).getByText("team-docs")).toBeInTheDocument();
    expect(onRemoved).not.toHaveBeenCalled();
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    expect(onRemoved).toHaveBeenCalledTimes(1);
  });

  it("asks for the user id erasure too when it is ticked", async () => {
    api.removePerson.mockResolvedValue(answer({ erasure_ids: ["e-own", "e-rows"] }));
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    fireEvent.click(within(dialog).getByRole("checkbox"));
    fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    await waitFor(() => expect(api.removePerson).toHaveBeenCalledWith("acme", "kim", true));
    const shown = await screen.findByRole("dialog", { name: "kim removed" });
    expect(within(shown).getByText("e-rows")).toBeInTheDocument();
  });

  it("says when nothing was erased and when what stays could not be read", async () => {
    api.removePerson.mockResolvedValue(answer({ erasure_ids: [], memories_written_left: null }));
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    const shown = await screen.findByRole("dialog", { name: "kim removed" });
    expect(within(shown).getByText(/nothing was erased/)).toBeInTheDocument();
    expect(within(shown).getByText(/could not be read/)).toBeInTheDocument();
  });

  it("keeps the dialog open with the server's refusal", async () => {
    api.removePerson.mockRejectedValue(
      new ApiError({ status: 412, code: "PRECONDITION_FAILED", message: "the last org admin of acme stays" }),
    );
    const onRemoved = vi.fn();
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={onRemoved} />);
    const dialog = await ask();
    fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "Remove kim" })).toBeInTheDocument();
    expect(onRemoved).not.toHaveBeenCalled();
  });
});
