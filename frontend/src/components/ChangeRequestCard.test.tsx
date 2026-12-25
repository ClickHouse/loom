// A card of the Suggestions tab: what agents ask a person to change on one memory, and the
// person's decision, bound to the version the card shows.
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getMemoryById, post } from "../api";
import type { ChangeRequest, ChangeSuggestion } from "../api/changeRequests";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import {
  ACCEPTED,
  askSentence,
  ChangeRequestCard,
  GONE,
  MOVED,
  NOT_WAITING,
  PERSON_DECIDES,
  REJECT_CONFIRM,
  WITHHELD,
} from "./ChangeRequestCard";
import { confirmAction } from "./ConfirmDialog";
import { toast } from "./Toast";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
  getMemoryById: vi.fn(),
}));
vi.mock("./ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("./Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./Toast")>()),
  toast: vi.fn(),
}));

const DECIDE = "/v1/memory.change_request_decide";
const text = (over: Partial<ChangeSuggestion> = {}): ChangeSuggestion => ({
  fingerprint: "f-1",
  action: "text",
  value: "Deploys freeze on Thursday",
  reason: "The calendar changed.",
  asked: 1,
  agents: 1,
  asked_agent: "claude",
  asked_at: "2026-12-02T09:00:00",
  changed_by: "",
  changed_at: null,
  ...over,
});
const request = (over: Partial<ChangeRequest> = {}): ChangeRequest => ({
  memory_id: "m-1",
  memory_key: "deploy/freeze",
  current: { value: "Deploys freeze on Friday", version_text: "1766000000000000001" },
  suggestions: [text()],
  may_decide: true,
  ...over,
});

const onDecided = vi.fn();
/** The card in a list that holds its buttons while a decision runs, as the tab does. */
function Harness({ card }: { card: ChangeRequest }) {
  const [busy, setBusy] = useState(false);
  return <ChangeRequestCard card={card} busy={busy} onBusy={setBusy} onDecided={onDecided} />;
}
const box = (name: "Current text" | "Suggested text") => screen.getByRole("group", { name });
const marks = (el: HTMLElement) => [...el.querySelectorAll("del, ins")].map((m) => `${m.tagName}:${m.textContent}`);

beforeEach(() => {
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" }, inspectedMemoryKey: null });
  vi.mocked(post).mockReset().mockResolvedValue({ decided: true });
  vi.mocked(getMemoryById).mockReset();
  vi.mocked(confirmAction).mockReset().mockResolvedValue(true);
  vi.mocked(toast).mockClear();
  onDecided.mockClear();
});
afterEach(cleanup);

describe("a change request card", () => {
  // Fails if a decision on a memory that changed since is told as made, keeps the older
  // text on the card, drops the focus, or if the next Accept is not bound to the newer one.
  it("a changed memory writes nothing and shows the newer text", async () => {
    vi.mocked(post).mockRejectedValueOnce(
      new ApiError({
        status: 409,
        code: "MEMORY_MOVED",
        message: "`deploy/freeze` changed since you read it. Nothing was written.",
        detail: {
          current: {
            value: "Deploys freeze on Monday",
            version_text: "1766000000000000002",
            changed_by: "human:dana",
            changed_at: "2026-12-03T10:00:00",
          },
        },
      }),
    );
    render(<Harness card={request()} />);
    const accept = screen.getByRole("button", { name: "Accept for deploy/freeze" });
    await userEvent.click(accept);
    expect(await screen.findByRole("alert")).toHaveTextContent(MOVED);
    expect(marks(box("Current text"))).toEqual(["DEL:removed: Monday"]);
    expect(screen.getByText("Changed by dana on 3 Dec, after this was suggested")).toBeVisible();
    expect(accept).toHaveFocus();
    expect(onDecided).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();

    await userEvent.click(accept);
    const sent = (version: string) => [
      DECIDE,
      {
        org: "acme",
        namespace: "team",
        memory_id: "m-1",
        fingerprint: "f-1",
        decision: "accept",
        if_version: version,
      },
    ];
    expect(vi.mocked(post).mock.calls).toEqual([sent("1766000000000000001"), sent("1766000000000000002")]);
    expect(toast).toHaveBeenCalledWith(ACCEPTED);
    expect(onDecided).toHaveBeenCalledExactlyOnceWith("f-1");
  });

  // Fails if a memory that changed after the agent read it does not say so before any press,
  // or one that did not change does.
  it("says who changed the memory after the change was suggested", () => {
    const changed = { changed_by: "human:dana", changed_at: "2026-12-03T10:00:00" };
    const { unmount } = render(<Harness card={request({ suggestions: [text(changed)] })} />);
    expect(screen.getByText("Changed by dana on 3 Dec, after this was suggested")).toBeVisible();
    unmount();
    render(<Harness card={request()} />);
    expect(screen.queryByText(/^Changed/)).toBeNull();
  });

  // Fails if a newer version of the same text names the last editor as having changed it
  // after the ask: a verify keeps the time of the last edit, a lock writes its own.
  it.each([
    ["a verify", "2026-12-01T10:00:00"],
    ["a lock", "2026-12-03T10:00:00"],
  ])("a newer version with the same text names no change: %s", async (_write, changed_at) => {
    const current = {
      ...request().current,
      version_text: "1766000000000000002",
      changed_by: "human:dana",
      changed_at,
    };
    vi.mocked(post).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "MEMORY_MOVED", message: "`deploy/freeze` changed.", detail: { current } }),
    );
    render(<Harness card={request()} />);
    await userEvent.click(screen.getByRole("button", { name: "Accept for deploy/freeze" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(MOVED);
    expect(screen.queryByText(/^Changed/)).toBeNull();
  });

  // Fails if a change with no text can be accepted, or its sentence loses the reason.
  it("no Accept without a text", async () => {
    const card = request({
      suggestions: [text({ action: "delete", value: null, reason: "replaced by deploy/freeze-v2" })],
    });
    vi.mocked(getMemoryById).mockResolvedValue({
      found: true,
      memory_id: "m-1",
      namespace: "team",
      agent: "cursor",
      user_id: "dana",
      session_id: "-",
      memory_key: "deploy/freeze",
      value: null,
      version: 1,
      pinned: true,
      created_at: null,
    });
    render(<Harness card={card} />);
    expect(screen.getByText("An agent asks to delete this memory: replaced by deploy/freeze-v2.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Accept/ })).toBeNull();
    expect(screen.queryByRole("group", { name: "Suggested text" })).toBeNull();
    expect(screen.getByRole("button", { name: "Reject for deploy/freeze" })).toBeVisible();
    // The row's own identity opens it: another person's row may hold the key too.
    await userEvent.click(screen.getByRole("button", { name: "Open memory deploy/freeze" }));
    await waitFor(() =>
      expect(useStore.getState()).toMatchObject({
        inspectedMemoryKey: "deploy/freeze",
        inspectedAgent: "cursor",
        inspectedOwner: { user_id: "dana", session_id: "-" },
      }),
    );
  });

  it.each([
    ["unverify", "An agent asks to remove the verification of this memory."],
    ["lower", "An agent asks to lower the confidence of this memory."],
    ["expire", "An agent asks to let this memory expire sooner."],
    ["unpin", "An agent asks to unpin this memory."],
  ])("words %s with no reason", (action, sentence) => {
    expect(askSentence({ action, reason: "" })).toBe(sentence);
  });

  // Fails if the words that differ are not marked, are told by colour alone, or if a
  // character that renders as nothing hides in the text an agent wrote.
  it("changed words are marked", async () => {
    const card = request({
      suggestions: [text({ value: "Deploys freeze on Thurs\u200bday", asked: 4, agents: 2 })],
    });
    const { container } = render(<Harness card={card} />);
    expect(marks(box("Current text"))).toEqual(["DEL:removed: Friday"]);
    expect(marks(box("Suggested text"))).toEqual(["INS:added: Thurs⟨U+200B⟩day"]);
    const item = screen.getByRole("listitem");
    expect(item).toHaveTextContent("asked 4 times by 2 agents, last by");
    expect(item).toHaveTextContent("claude");
    expect(item).toHaveTextContent("The calendar changed.");
    expect(await axeViolations(container)).toEqual([]);
  });

  // Fails if a memory found sensitive keeps the texts and the reason on the card, or an
  // Accept, which the server refuses for it.
  it("a sensitive memory shows no text and no Accept", async () => {
    const current = { value: null, withheld: true, version_text: "1766000000000000002" };
    vi.mocked(post).mockRejectedValueOnce(
      new ApiError({ status: 409, code: "MEMORY_MOVED", message: "`deploy/freeze` changed.", detail: { current } }),
    );
    render(<Harness card={request()} />);
    await userEvent.click(screen.getByRole("button", { name: "Accept for deploy/freeze" }));
    expect(await screen.findByText(WITHHELD)).toBeVisible();
    expect(screen.getByText("An agent asks to change the text of this memory.")).toBeVisible();
    expect(screen.queryByText("The calendar changed.")).toBeNull();
    expect(screen.queryByRole("group")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Accept/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Open memory deploy/freeze" })).toHaveFocus();
    expect(screen.getByRole("button", { name: "Reject for deploy/freeze" })).toBeVisible();
  });

  // Fails if a rejection, which holds for every later ask, is sent without a confirm.
  it("Reject asks first", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<Harness card={request({ suggestions: [text(), text({ fingerprint: "f-2", value: "None" })] })} />);
    const reject = screen.getByRole("button", { name: "Reject change 2 for deploy/freeze" });
    await userEvent.click(reject);
    expect(confirmAction).toHaveBeenCalledWith(REJECT_CONFIRM);
    expect(post).not.toHaveBeenCalled();
    await userEvent.click(reject);
    expect(post).toHaveBeenCalledWith(DECIDE, expect.objectContaining({ fingerprint: "f-2", decision: "reject" }));
    expect(onDecided).toHaveBeenCalledWith("f-2");
  });

  // Fails if a refusal over a pin elsewhere or a lock leaves the card with nothing said, or
  // takes the card away, or if a deleted memory is told by an id the card never shows.
  it.each([
    [409, "PINNED_CONFLICT", "`deploy/freeze` is pinned under another agent", /is pinned under another agent\.$/],
    [404, "RESOURCE_NOT_FOUND", "no live memory has that id in the namespace", GONE],
  ])("another refusal stands on the card: %i %s", async (status, code, message, line) => {
    vi.mocked(post).mockRejectedValueOnce(new ApiError({ status, code, message }));
    render(<Harness card={request()} />);
    await userEvent.click(screen.getByRole("button", { name: /^Accept/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(line);
    expect(onDecided).not.toHaveBeenCalled();
  });

  // Fails if a change somebody decided first is told as accepted.
  it("says a change that no longer waits was not decided here", async () => {
    vi.mocked(post).mockResolvedValue({ decided: false });
    render(<Harness card={request()} />);
    await userEvent.click(screen.getByRole("button", { name: /^Accept/ }));
    expect(toast).toHaveBeenCalledExactlyOnceWith(NOT_WAITING, "info");
    expect(onDecided).toHaveBeenCalledWith("f-1");
  });

  // Fails if a caller who may not decide sees a button, or is not told who decides.
  it("shows no button to a caller who may not decide", async () => {
    vi.mocked(getMemoryById).mockResolvedValue({
      found: false,
      memory_id: "",
      namespace: "",
      memory_key: "",
      value: null,
      version: null,
      pinned: false,
      created_at: null,
    });
    render(<Harness card={request({ may_decide: false })} />);
    expect(screen.getByText(PERSON_DECIDES)).toBeVisible();
    const card = screen.getByRole("region", { name: "deploy/freeze" });
    // The key alone, which opens the memory.
    expect(
      within(card)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["deploy/freeze"]);
    await userEvent.click(within(card).getByRole("button"));
    expect(await screen.findByRole("alert")).toHaveTextContent(GONE);
  });
});
