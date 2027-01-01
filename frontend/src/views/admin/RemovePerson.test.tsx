import { cleanup, fireEvent, render, screen, waitFor, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PersonRemoved } from "../../api/person";
import { ApiError, MAY_HAVE_SAVED } from "../../lib/errors";
import { axeViolations } from "../../test/axe";
import { isPerson, RemovePersonAction } from "./RemovePerson";

const api = vi.hoisted(() => ({ removePerson: vi.fn(), previewRemoval: vi.fn() }));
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
  shared_owned: [],
  erasure_ids: ["e-own"],
  memories_written_left: [{ namespace: "team-docs", memories: 4 }],
  memories_written_left_truncated: false,
  ...over,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

// What the dry run answers: the namespaces the removal would erase, nothing done.
const plan = (over: Partial<PersonRemoved> = {}): PersonRemoved =>
  answer({ sessions: 0, tokens: 0, grants_revoked: 0, released: [], erasure_ids: [], ...over });

const ask = async () => {
  await userEvent.click(screen.getByRole("button", { name: "Remove person: kim" }));
  return screen.findByRole("dialog", { name: "Remove kim" });
};

const confirm = async (dialog: HTMLElement) => {
  await within(dialog).findByText("kim", { selector: "li" });
  fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
};

describe("RemovePersonAction", () => {
  it("lists what it erases, removes the person once their name is typed, then names the erasures and what stays", async () => {
    api.previewRemoval.mockResolvedValue(plan({ erased_namespaces: ["kim", "personal-kim"], shared_owned: ["docs"] }));
    api.removePerson.mockResolvedValue(
      answer({ erased_namespaces: ["kim", "personal-kim"], released: ["kim", "personal-kim"], shared_owned: ["docs"] }),
    );
    const onRemoved = vi.fn();
    const { container } = render(<RemovePersonAction org="acme" subject="kim" onRemoved={onRemoved} />);
    expect(await axeViolations(container)).toEqual([]);
    const dialog = await ask();
    const remove = within(dialog).getByRole("button", { name: "Remove person" });
    expect(api.previewRemoval).toHaveBeenCalledWith("acme", "kim");
    expect(await within(dialog).findByText("personal-kim")).toBeInTheDocument();
    expect(within(dialog).getByText("docs")).toBeInTheDocument();
    expect(remove).toBeDisabled();
    await confirm(dialog);
    fireEvent.click(remove);
    await waitFor(() => expect(api.removePerson).toHaveBeenCalledWith("acme", "kim", false));
    const shown = await screen.findByRole("dialog", { name: "kim removed" });
    expect(within(shown).getByText("e-own")).toBeInTheDocument();
    expect(within(shown).getByText("personal-kim")).toBeInTheDocument();
    expect(within(shown).getByText(/completed/)).toBeInTheDocument();
    expect(within(shown).getByText("docs")).toBeInTheDocument();
    expect(within(shown).getByText("team-docs")).toBeInTheDocument();
    expect(onRemoved).not.toHaveBeenCalled();
    await userEvent.click(within(shown).getByRole("button", { name: "Done" }));
    expect(onRemoved).toHaveBeenCalledTimes(1);
  });

  it("removes nothing while what it erases is unread, and shows why it would be refused", async () => {
    api.previewRemoval.mockRejectedValue(
      new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "the last org admin of acme stays" }),
    );
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
    expect(within(dialog).getByRole("button", { name: "Remove person" })).toBeDisabled();
    expect(api.removePerson).not.toHaveBeenCalled();
  });

  it("words a dry run's 503 as a read's: it saved nothing, so it says to try again", async () => {
    api.previewRemoval.mockRejectedValue(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "the namespace store is down",
        detail: { category: "dependency", retryable: false },
      }),
    );
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("Try again in a moment.");
    expect(alert).not.toHaveTextContent("may have been saved");
  });

  it("asks for the user id erasure too when it is ticked", async () => {
    api.previewRemoval.mockResolvedValue(plan());
    api.removePerson.mockResolvedValue(answer({ erasure_ids: ["e-own", "e-rows"] }));
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    fireEvent.click(within(dialog).getByRole("checkbox"));
    await confirm(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    await waitFor(() => expect(api.removePerson).toHaveBeenCalledWith("acme", "kim", true));
    const shown = await screen.findByRole("dialog", { name: "kim removed" });
    expect(within(shown).getByText("e-rows")).toBeInTheDocument();
  });

  it("says when nothing was erased and when what stays could not be read", async () => {
    api.previewRemoval.mockResolvedValue(plan({ erased_namespaces: [] }));
    api.removePerson.mockResolvedValue(
      answer({ erasure_ids: [], erased_namespaces: [], released: [], memories_written_left: null }),
    );
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    expect(await within(dialog).findByText(/nothing of theirs is erased/)).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("Type kim to confirm"), { target: { value: "kim" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    const shown = await screen.findByRole("dialog", { name: "kim removed" });
    expect(within(shown).getByText(/none was erased/)).toBeInTheDocument();
    expect(within(shown).getByText(/could not be read/)).toBeInTheDocument();
  });

  it.each(["removal_unfinished", "erasure_unfinished"])(
    "shows a removal's own 503 (%s) in the server's words, which say what to send next",
    async (reason) => {
      api.previewRemoval.mockResolvedValue(plan());
      const said = "the revocation after the release did not finish: send the removal again";
      api.removePerson.mockRejectedValue(
        new ApiError({
          status: 503,
          code: "BACKEND_UNAVAILABLE",
          message: said,
          detail: { category: "dependency", retryable: false, reason },
        }),
      );
      render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
      const dialog = await ask();
      await confirm(dialog);
      fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
      const alert = await within(dialog).findByRole("alert");
      expect(alert.textContent).toBe(`${said}.`);
      expect(within(dialog).queryByText(/Before it stopped/)).toBeNull();
    },
  );

  it.each([
    {
      failure: "a removal's own 503",
      error: {
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message:
          "the second read of their namespaces did not finish: send the removal again for each of 'kim', 'kim@acme.example'",
        detail: {
          category: "dependency",
          retryable: false,
          reason: "removal_unfinished",
          erasure_ids: ["e-own", "e-rows"],
          released: ["personal-kim", "kim"],
        },
      },
      finished: "Before it stopped, the removal completed erasures e-own, e-rows and released personal-kim, kim.",
    },
    {
      failure: "a 403 of a namespace the second read found",
      error: {
        status: 403,
        code: "AUTH_INSUFFICIENT",
        message: "the person's own namespace 'personal-kim-2' is restricted",
        detail: { erasure_ids: ["e-own"], released: [] },
      },
      finished: "Before it stopped, the removal completed erasure e-own.",
    },
  ])("names what the removal finished before $failure, under the server's words", async ({ error, finished }) => {
    api.previewRemoval.mockResolvedValue(plan());
    api.removePerson.mockRejectedValue(new ApiError(error));
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    await confirm(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(error.message);
    expect(alert).toHaveTextContent(finished);
  });

  // Pins the contract with the server's dry-run body (no reason, retryable, the cause's
  // wait): the preview reads its error as any read's, which this case keeps.
  it("words a dry run's unread check as a read's, with the server's wait and no removal to send", async () => {
    api.previewRemoval.mockRejectedValue(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "whether this caller reads 'personal-kim' could not be read",
        detail: { category: "dependency", retryable: true, retry_after_s: 5 },
      }),
    );
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent("could not be read. Try again in 5 s.");
    expect(alert).not.toHaveTextContent(/send the removal|may have been saved/);
  });

  it.each([
    {
      failure: "a 500",
      error: { status: 500, code: "INTERNAL_ERROR", message: "request_id=r-1", detail: { retryable: false } },
      shown: ["Loom hit an internal error.", MAY_HAVE_SAVED],
    },
    {
      failure: "a store's 503 the removal did not word",
      error: {
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "ClickHouse is unavailable",
        detail: { category: "dependency", retryable: false },
      },
      shown: ["A service Loom relies on failed: ClickHouse is unavailable.", MAY_HAVE_SAVED],
    },
    {
      failure: "a store's 503 that can be retried",
      error: {
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "the lease is held",
        detail: { category: "dependency", retryable: true, retry_after_s: 5 },
      },
      shown: ["A service Loom relies on failed: the lease is held.", "Try again in 5 s."],
    },
  ])("keeps the lead-in and tail on $failure", async ({ error, shown }) => {
    api.previewRemoval.mockResolvedValue(plan());
    api.removePerson.mockRejectedValue(new ApiError(error));
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={() => {}} />);
    const dialog = await ask();
    await confirm(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    const alert = await within(dialog).findByRole("alert");
    for (const words of shown) expect(alert).toHaveTextContent(words);
  });

  it("keeps the dialog open with the server's refusal", async () => {
    api.previewRemoval.mockResolvedValue(plan());
    api.removePerson.mockRejectedValue(
      new ApiError({ status: 503, code: "BACKEND_UNAVAILABLE", message: "erasure e-own is failed" }),
    );
    const onRemoved = vi.fn();
    render(<RemovePersonAction org="acme" subject="kim" onRemoved={onRemoved} />);
    const dialog = await ask();
    await confirm(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove person" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(screen.getByRole("dialog", { name: "Remove kim" })).toBeInTheDocument();
    expect(onRemoved).not.toHaveBeenCalled();
  });
});

describe("isPerson", () => {
  it("takes a person's subject and none the server refuses", () => {
    expect(isPerson("kim")).toBe(true);
    expect(isPerson("kim@acme.example")).toBe(true);
    for (const s of ["sa:ci", "user:kim", "group:eng", "agent:a", "platform:ops", "Public", "everyone", ""]) {
      expect(isPerson(s)).toBe(false);
    }
  });
});
