/**
 * A mirrored source's disclosure setting: picking a choice saves it alone, and an answer
 * from a server that did not apply it (`ignored_args`) leaves the choice as it was and
 * says why.
 */
import { cleanup, render, screen, waitFor } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { toast } from "../../components/Toast";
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

function renderSetting() {
  render(<DisclosureSetting org="acme" namespace="eng" name="team-drive" value="declassify_role" />);
}

beforeEach(() => {
  update.mockReset();
  vi.mocked(toast).mockReset();
});
afterEach(cleanup);

describe("DisclosureSetting", () => {
  // Fails when a pick sends more than the one field, or the saved choice is not shown.
  it("saves the choice alone", async () => {
    update.mockResolvedValue({ name: "team-drive", disclosure: "off" } as never);
    renderSetting();
    await userEvent.click(screen.getByRole("radio", { name: /Nobody/ }));
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1));
    expect(update).toHaveBeenCalledWith({ org: "acme", namespace: "eng" }, "team-drive", { disclosure: "off" });
    await waitFor(() => expect(screen.getByRole("radio", { name: /Nobody/ })).toBeChecked());
    expect(toast).toHaveBeenCalledWith("Disclosure from team-drive turned off", "ok");
  });

  // Fails when a server a release behind, which ignored the field, reads as a saved change.
  it("keeps the choice when the server did not apply it", async () => {
    update.mockResolvedValue({ name: "team-drive", ignored_args: ["disclosure"] } as never);
    renderSetting();
    await userEvent.click(screen.getByRole("radio", { name: /Nobody/ }));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByRole("radio", { name: /Holders of the declassify role/ })).toBeChecked();
    expect(toast).not.toHaveBeenCalled();
  });
});
