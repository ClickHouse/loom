import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { axeViolations, unlabeledControls } from "../test/axe";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { ApiError } from "../lib/errors";
import { AUDIENCE_FIXED_TEXT, BLANK_SYNC, type KnowledgeSource } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { EditSourceItemsDialog } from "./EditSourceItemsDialog";

vi.mock("../api/knowledgeSources", async (load) => ({
  ...(await load<typeof import("../api/knowledgeSources")>()),
  updateKnowledgeSource: vi.fn(),
}));

const NS = { org: "acme", namespace: "col-team" };
const CONFIG = {
  provider: "zoom",
  scope: "users",
  users: ["ada@example.com", "grace@example.com"],
  backfill_days: 90,
  audience: "participants",
  audience_groups: ["team@example.com"],
};
const SOURCE: KnowledgeSource = {
  name: "calls",
  kind: "recording",
  credential_mode: "shared",
  access: "mirrored",
  items: [],
  include: [],
  config: CONFIG,
  created_by: "",
  created_at: "",
  sync: BLANK_SYNC,
};
const NOTICE =
  'Meetings recorded or transcribed in the meeting store by the 3 people this source names are copied into the Loom namespace "Team".';
const UPDATED = {
  name: "calls",
  items: [],
  include: [],
  config: CONFIG,
  added: [],
  removed: [],
  probe: { documents: 0, more: false, sample: [] },
};

beforeEach(() => {
  vi.resetAllMocks();
  useStore.setState({
    authed: true,
    sessionExpired: false,
    identity: { ...NS, agent: "loom-ui" },
    whoami: { authenticated: true, subject: "admin", org: "acme", roles: ["admin"] },
  });
});
afterEach(() => {
  cleanup();
  useStore.setState({ whoami: null });
});

function open() {
  const onClose = vi.fn(),
    onUpdated = vi.fn();
  render(<EditSourceItemsDialog {...NS} source={SOURCE} canManage onClose={onClose} onUpdated={onUpdated} />);
  return { onClose, onUpdated };
}

describe("EditSourceItemsDialog of a recording source", () => {
  // Fails when the edit starts from anything but the stored config, lets the audience
  // change, sends less than the whole config, or saves a widening without the notice and
  // the person's statement that it was given.
  it("sends the whole config, and once the notice is asked for, again with the statement", async () => {
    const callbacks = open();
    const people = screen.getByLabelText(/^People/);
    expect(people).toHaveValue("ada@example.com\ngrace@example.com");
    expect(screen.getByText("Who reads the copies: Only attendees")).toBeInTheDocument();
    expect(screen.getByText(AUDIENCE_FIXED_TEXT)).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Who reads the copies" })).toBeNull();
    expect(screen.queryByRole("switch", { name: "Recording links" })).toBeNull();
    const save = screen.getByRole("button", { name: "Save changes" });
    expect(save).toBeDisabled();
    fireEvent.change(people, { target: { value: "ada@example.com\ngrace@example.com\nalan@example.com" } });
    const widened = { ...CONFIG, users: [...CONFIG.users, "alan@example.com"] };
    vi.mocked(updateKnowledgeSource)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "BAD_CONFIG",
          message: "notice required",
          detail: { reason: "notice_required", notice: NOTICE },
        }),
      )
      .mockResolvedValueOnce({ ...UPDATED, config: widened });
    await userEvent.click(save);
    expect(updateKnowledgeSource).toHaveBeenLastCalledWith(NS, "calls", { config: widened });
    expect(await screen.findByText(NOTICE)).toBeInTheDocument();
    expect(save).toBeDisabled();
    expect(unlabeledControls(document.body)).toEqual([]);
    expect(await axeViolations(document.body)).toEqual([]);
    fireEvent.click(screen.getByRole("checkbox", { name: "I gave this notice to the people whose meetings it reads" }));
    await userEvent.click(save);
    await waitFor(() => expect(callbacks.onClose).toHaveBeenCalledOnce());
    expect(updateKnowledgeSource).toHaveBeenLastCalledWith(NS, "calls", {
      config: { ...widened, participants_notified: true },
    });
    expect(callbacks.onUpdated).toHaveBeenCalledOnce();
  });

  it("asks for the notice again once the config moves past the one it was given for", async () => {
    open();
    const people = screen.getByLabelText(/^People/);
    fireEvent.change(people, { target: { value: "ada@example.com\ngrace@example.com\nalan@example.com" } });
    vi.mocked(updateKnowledgeSource).mockRejectedValue(
      new ApiError({ status: 422, code: "BAD_CONFIG", detail: { reason: "notice_required", notice: NOTICE } }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    const statement = await screen.findByRole("checkbox", {
      name: "I gave this notice to the people whose meetings it reads",
    });
    fireEvent.click(statement);
    fireEvent.change(people, { target: { value: "ada@example.com\nalan@example.com" } });
    expect(screen.queryByText(NOTICE)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(updateKnowledgeSource).toHaveBeenLastCalledWith(NS, "calls", {
      config: { ...CONFIG, users: ["ada@example.com", "alan@example.com"] },
    });
  });

  it("words a refusal of only attendees' controls with the form's line", async () => {
    open();
    fireEvent.change(screen.getByLabelText(/^People/), { target: { value: "ada@example.com" } });
    vi.mocked(updateKnowledgeSource).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "BAD_CONFIG",
        message: "config.audience: participants needs mirrored sources",
        detail: { reason: "mirrored_sources_off" },
      }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Per item (only attendees) needs mirrored sources, which are off or not ready yet on this deployment",
    );
  });
});
