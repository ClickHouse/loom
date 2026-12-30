/**
 * A mirrored source's disclosure setting: picking a choice saves it alone, and an answer
 * from a server that did not apply it (`ignored_args`) leaves the choice as it was and
 * says why. A setting the server could not read, or whose stored choice it does not write,
 * shows no choice, and the line that says so describes the choices and promises no save;
 * either pick is sent, and the server's refusal of one shows, as it does for a pick on a
 * setting the server read, which keeps its choice. A choice saved here shows until a later
 * read of the details reads the setting, and a stored choice is reported, so that the
 * details hold it too, whether or not the setting is still on the page.
 */
import { act, cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { toast } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { DisclosureSetting } from "./DisclosureSetting";

vi.mock("../../api/knowledgeSources", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));
vi.mock("../../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../components/Toast")>()),
  toast: vi.fn(),
}));

const update = vi.mocked(updateKnowledgeSource);
const onSaved = vi.fn();
const UNREAD_LINE = /Loom couldn't read this source's disclosure setting/;
// A refused change of the setting. The words are this file's own: the dashboard shows the
// ones the server answers, whatever they are.
const REFUSAL = "The controls hold a value the server does not read, so the option is unchanged.";
const REFUSED = new ApiError({
  status: 409,
  code: "PRECONDITION_FAILED",
  message: REFUSAL,
  detail: { reason: "retention_unreadable" },
});

/** The setting as read `readNumber` of the details answered it. */
function setting(answer: { value: "declassify_role" | "off"; unread: boolean }, readNumber = 1) {
  return (
    <DisclosureSetting
      org="acme"
      namespace="eng"
      name="team-drive"
      {...answer}
      readNumber={readNumber}
      onSaved={onSaved}
    />
  );
}

function renderSetting() {
  render(setting({ value: "declassify_role", unread: false }));
}

const radio = (name: RegExp) => screen.getByRole("radio", { name });
const group = () => screen.getByRole("radiogroup", { name: "Who may publish rows drawn from its items" });

beforeEach(() => {
  update.mockReset();
  onSaved.mockReset();
  vi.mocked(toast).mockReset();
});
afterEach(cleanup);

describe("DisclosureSetting", () => {
  // Fails when a pick sends more than the one field, the saved choice is not shown, or the
  // save is not reported with its choice: a read of the details in flight would then
  // answer over it.
  it("saves the choice alone", async () => {
    update.mockResolvedValue({ name: "team-drive", disclosure: "off" } as never);
    renderSetting();
    await userEvent.click(screen.getByRole("radio", { name: /Nobody/ }));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "team-drive", { disclosure: "off" });
    await waitFor(() => expect(screen.getByRole("radio", { name: /Nobody/ })).toBeChecked());
    expect(toast).toHaveBeenCalledWith("Disclosure from team-drive turned off", "ok");
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onSaved).toHaveBeenCalledWith("off");
  });

  // Fails when a save that answers after the setting left the page is not reported: the
  // details would hold the choice stored before it.
  it("reports a choice the server stored after the setting left the page", async () => {
    let stored: (out: never) => void = () => {};
    update.mockImplementationOnce(() => new Promise((resolve) => void (stored = resolve)));
    const { unmount } = render(setting({ value: "declassify_role", unread: false }));
    await userEvent.click(radio(/Nobody/));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    unmount();
    await act(async () => stored({ name: "team-drive", disclosure: "off" } as never));
    expect(onSaved).toHaveBeenCalledWith("off");
    expect(toast).not.toHaveBeenCalled();
  });

  // Fails when a server a release behind, which ignored the field, reads as a saved change.
  it("keeps the choice when the server did not apply it", async () => {
    update.mockResolvedValue({ name: "team-drive", ignored_args: ["disclosure"] } as never);
    renderSetting();
    await userEvent.click(screen.getByRole("radio", { name: /Nobody/ }));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByRole("radio", { name: /Holders of the declassify role/ })).toBeChecked();
    expect(toast).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when the `off` the server answers for a setting it could not read shows as the
  // stored choice: picking "Nobody" would then send nothing while the source may allow
  // disclosure.
  it("shows a setting the server could not read with no choice, and sends either pick", async () => {
    update.mockResolvedValue({ name: "team-drive", disclosure: "off" } as never);
    render(setting({ value: "off", unread: true }));
    expect(screen.getByText(UNREAD_LINE)).toBeInTheDocument();
    expect(radio(/Nobody/)).not.toBeChecked();
    expect(radio(/Holders of the declassify role/)).not.toBeChecked();
    await userEvent.click(radio(/Nobody/));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "team-drive", { disclosure: "off" });
    // The saved choice shows, and the setting reads as known.
    await waitFor(() => expect(radio(/Nobody/)).toBeChecked());
    expect(screen.queryByText(UNREAD_LINE)).toBeNull();
  });

  // Fails when the line of an unread setting says a pick sets it: the server refuses a
  // change while it cannot read the stored choice, and one over a choice it does not
  // write, which a later read answers the same way. Fails too when the refusal's words are
  // not shown, or a refused save reads as a stored choice.
  it("promises no save of an unread setting, and keeps it unread when the server refuses the pick", async () => {
    update.mockRejectedValue(REFUSED);
    render(setting({ value: "off", unread: true }));
    expect(group()).toHaveAccessibleDescription(
      "Loom couldn't read this source's disclosure setting, or it holds a choice this server does not offer. Open the source again in a minute, or after the upgrade. Until Loom can read it, a choice picked here is not saved.",
    );
    await userEvent.click(radio(/Holders of the declassify role/));
    expect(await screen.findByRole("alert")).toHaveTextContent(REFUSAL);
    expect(update).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "team-drive", {
      disclosure: "declassify_role",
    });
    expect(screen.getByText(UNREAD_LINE)).toBeInTheDocument();
    expect(radio(/Holders of the declassify role/)).not.toBeChecked();
    expect(radio(/Nobody/)).not.toBeChecked();
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when a pick the server refuses on a setting it read shows as the stored choice,
  // is reported as saved, or hides the refusal's words: the server refuses to allow
  // disclosure over a controls row whose other values it cannot read.
  it("keeps the choice the server read when it refuses the pick, and shows the refusal", async () => {
    update.mockRejectedValue(REFUSED);
    render(setting({ value: "off", unread: false }));
    expect(group()).not.toHaveAccessibleDescription();
    await userEvent.click(radio(/Holders of the declassify role/));
    expect(await screen.findByRole("alert")).toHaveTextContent(REFUSAL);
    expect(update).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "team-drive", {
      disclosure: "declassify_role",
    });
    expect(radio(/Nobody/)).toBeChecked();
    expect(radio(/Holders of the declassify role/)).not.toBeChecked();
    expect(screen.queryByText(UNREAD_LINE)).toBeNull();
    expect(toast).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    // The pick is sent again: a refused one is not held as the choice.
    await userEvent.click(radio(/Holders of the declassify role/));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(2));
  });

  // Fails when the line that says the setting could not be read is not the description of
  // the choices, which a reader who moves to them hears, or is drawn twice.
  it("describes the choices by the line that says the setting could not be read", () => {
    const { rerender } = render(setting({ value: "off", unread: true }, 1));
    expect(group()).toHaveAccessibleDescription(UNREAD_LINE);
    expect(screen.getAllByText(UNREAD_LINE)).toHaveLength(1);
    // A setting the server read has no such line.
    rerender(setting({ value: "off", unread: false }, 2));
    expect(group()).not.toHaveAccessibleDescription();
  });

  // Fails when a setting read after one that failed keeps the line that says so, or a
  // choice saved here gives way to a later read that failed.
  it("follows a later read until a choice is saved here", async () => {
    update.mockResolvedValue({ name: "team-drive", disclosure: "off" } as never);
    const { rerender } = render(setting({ value: "off", unread: true }, 1));
    rerender(setting({ value: "declassify_role", unread: false }, 2));
    expect(screen.queryByText(UNREAD_LINE)).toBeNull();
    expect(radio(/Holders of the declassify role/)).toBeChecked();
    await userEvent.click(radio(/Nobody/));
    await waitFor(() => expect(radio(/Nobody/)).toBeChecked());
    rerender(setting({ value: "off", unread: true }, 3));
    expect(radio(/Nobody/)).toBeChecked();
    expect(screen.queryByText(UNREAD_LINE)).toBeNull();
  });

  // Fails when a read that could not read the setting, after one that read it and with no
  // choice saved here, leaves the earlier read's choice selected.
  it("shows no choice once a later read could not read the setting", () => {
    const { rerender } = render(setting({ value: "declassify_role", unread: false }, 1));
    expect(radio(/Holders of the declassify role/)).toBeChecked();
    rerender(setting({ value: "off", unread: true }, 2));
    expect(group()).toHaveAccessibleDescription(UNREAD_LINE);
    expect(radio(/Holders of the declassify role/)).not.toBeChecked();
    expect(radio(/Nobody/)).not.toBeChecked();
  });

  // Fails when a choice saved here outlives a later read that read the setting: a change
  // another administrator made since would show as the saved choice, and picking that
  // choice would send nothing.
  it("gives a saved choice up to a later read that read the setting", async () => {
    update.mockResolvedValue({ name: "team-drive", disclosure: "off" } as never);
    const answered = { value: "declassify_role", unread: false } as const;
    const { rerender } = render(setting(answered, 1));
    await userEvent.click(radio(/Nobody/));
    await waitFor(() => expect(radio(/Nobody/)).toBeChecked());
    // The later read answers what the first did: only its number says that it arrived.
    rerender(setting(answered, 2));
    expect(radio(/Holders of the declassify role/)).toBeChecked();
    await userEvent.click(radio(/Nobody/));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(2));
  });
});
