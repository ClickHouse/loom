import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api/webhooks";
import type { Webhook, WebhookDelivery } from "../api/webhooks";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ROLLOUT_LINE } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import type { KnowledgeSourceList } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { WebhooksSection } from "./WebhooksSection";

vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../api/webhooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/webhooks")>();
  return {
    ...actual,
    listWebhooks: vi.fn(),
    registerWebhook: vi.fn(async () => ({})),
    removeWebhook: vi.fn(async () => ({ removed: true })),
    listWebhookDeliveries: vi.fn(async () => ({
      deliveries: [
        {
          event_id: "e1",
          event_type: "memory.written",
          memory_key: "deploy_window",
          occurred_at: "2000-01-01 00:00:00",
          status: "dead",
          attempts: 6,
          last_status: 500,
          last_error: "",
        },
      ],
    })),
  };
});

const HOOK: Webhook = {
  webhook_id: "w1",
  url: "https://hooks.example.com/loom",
  secret_ref: "LOOM_WEBHOOK_SECRET_ACME__CI",
  events: [...api.WEBHOOK_EVENTS],
  created_at: "2000-01-01 00:00:00",
  secret_present: false,
};
const scope = { org: "acme", namespace: "team" };

beforeEach(() => {
  useStore.setState({ identity: { ...scope, agent: "loom-ui" } });
  vi.mocked(api.listWebhooks).mockResolvedValue({ webhooks: [HOOK] });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("WebhooksSection", () => {
  it("for a role that cannot manage them, says why, reads nothing, and its Add opens nothing", async () => {
    const reason = "Needs admin on team. An admin of it can grant that.";
    render(<WebhooksSection unavailable={reason} />);
    const add = screen.getByRole("button", { name: "Add webhook" });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveAccessibleDescription(reason);
    expect(screen.getAllByText(reason).length).toBeGreaterThan(0);
    await userEvent.click(add);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.listWebhooks).not.toHaveBeenCalled();
  });

  it("says a failed list read failed, with Retry, and a failed deliveries read too", async () => {
    vi.mocked(api.listWebhooks).mockRejectedValueOnce(new Error("boom"));
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByText(HOOK.url)).toBeInTheDocument();
    vi.mocked(api.listWebhookDeliveries).mockRejectedValueOnce(new Error("boom"));
    await userEvent.click(screen.getByRole("button", { name: `Deliveries for ${HOOK.url}` }));
    const dialog = await screen.findByRole("dialog", { name: "Deliveries" });
    await userEvent.click(await within(dialog).findByRole("button", { name: "Retry" }));
    expect(await within(dialog).findByText("deploy_window")).toBeInTheDocument();
  });

  it("names the org's secret prefix", () => {
    expect(api.webhookSecretPrefix("acme-x")).toBe("LOOM_WEBHOOK_SECRET_ACME_2DX__");
    expect(api.webhookSecretPrefix("acme_x")).toBe("LOOM_WEBHOOK_SECRET_ACME_5FX__");
  });

  it("drops the listed webhooks when the role falls below the gate", async () => {
    const { rerender } = render(<WebhooksSection />);
    expect(await screen.findByText(HOOK.url)).toBeInTheDocument();
    rerender(<WebhooksSection unavailable="Needs admin on team. An admin of it can grant that." />);
    await waitFor(() => expect(screen.queryByText(HOOK.url)).toBeNull());
    expect(screen.queryByRole("button", { name: /Deliveries/ })).toBeNull();
  });

  it("lists a webhook and says when the server lacks its secret", async () => {
    render(<WebhooksSection />);
    expect(await screen.findByText(HOOK.url)).toBeInTheDocument();
    expect(screen.getByText("every memory event", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("Secret not set")).toBeInTheDocument();
  });

  it("closes an open Deliveries when the role falls below the gate", async () => {
    const { rerender } = render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Deliveries for ${HOOK.url}` }));
    expect(await screen.findByRole("dialog", { name: "Deliveries" })).toBeInTheDocument();
    rerender(<WebhooksSection unavailable="Needs admin on team. An admin of it can grant that." />);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Deliveries" })).toBeNull());
  });

  it("closes an open Add webhook when the role falls below the gate, and sends nothing", async () => {
    vi.mocked(api.listWebhooks).mockResolvedValueOnce({ webhooks: [] });
    const { rerender } = render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    expect(await screen.findByRole("dialog", { name: "Add webhook" })).toBeInTheDocument();
    rerender(<WebhooksSection unavailable="Needs admin on team. An admin of it can grant that." />);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add webhook" })).toBeNull());
    expect(api.registerWebhook).not.toHaveBeenCalled();
  });

  it("adds a webhook for the events left checked", async () => {
    vi.mocked(api.listWebhooks).mockResolvedValueOnce({ webhooks: [] });
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    const dialog = await screen.findByRole("dialog", { name: "Add webhook" });
    await userEvent.type(within(dialog).getByLabelText("URL"), "https://x.example.com/h");
    await userEvent.type(within(dialog).getByLabelText("Secret variable"), "LOOM_WEBHOOK_SECRET_ACME__X");
    await userEvent.click(within(dialog).getByRole("checkbox", { name: "memory.written" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Add webhook" }));
    await waitFor(() =>
      expect(api.registerWebhook).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        "https://x.example.com/h",
        "LOOM_WEBHOOK_SECRET_ACME__X",
        api.WEBHOOK_EVENTS.filter((e) => e !== "memory.written"),
      ),
    );
    await waitFor(() => expect(api.listWebhooks).toHaveBeenCalledTimes(2));
  });

  it("adds the erasure notice only when it is checked", async () => {
    vi.mocked(api.listWebhooks).mockResolvedValueOnce({ webhooks: [] });
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    const dialog = await screen.findByRole("dialog", { name: "Add webhook" });
    const notice = within(dialog).getByRole("checkbox", { name: api.ERASURE_NOTICE });
    expect(notice).not.toBeChecked();
    await userEvent.type(within(dialog).getByLabelText("URL"), "https://x.example.com/h");
    await userEvent.type(within(dialog).getByLabelText("Secret variable"), "LOOM_WEBHOOK_SECRET_ACME__X");
    await userEvent.click(notice);
    await userEvent.click(within(dialog).getByRole("button", { name: "Add webhook" }));
    await waitFor(() =>
      expect(api.registerWebhook).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        "https://x.example.com/h",
        "LOOM_WEBHOOK_SECRET_ACME__X",
        [...api.WEBHOOK_EVENTS, api.ERASURE_NOTICE],
      ),
    );
  });

  it("only submits a filtered webhook with a tag and write events", async () => {
    vi.mocked(api.listWebhooks)
      .mockResolvedValueOnce({ webhooks: [] })
      .mockResolvedValueOnce({ webhooks: [{ ...HOOK, events: ["memory.revised"], require_tag: "team:blue" }] });
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Add webhook" }));
    await userEvent.type(dialog.getByLabelText("URL"), HOOK.url);
    await userEvent.type(dialog.getByLabelText("Secret variable"), HOOK.secret_ref);
    await userEvent.click(dialog.getByRole("checkbox", { name: /specific tag/ }));
    expect(dialog.queryByRole("checkbox", { name: "memory.erased" })).toBeNull();
    expect(dialog.queryByRole("checkbox", { name: "source.erasure_notice" })).toBeNull();
    const submit = dialog.getByRole("button", { name: "Add webhook" });
    expect(submit).toBeDisabled();
    const tag = dialog.getByLabelText("Required tag");
    await userEvent.type(tag, "two tags");
    expect(submit).toBeDisabled();
    await userEvent.clear(tag);
    await userEvent.type(tag, "team:blue");
    await userEvent.click(dialog.getByRole("checkbox", { name: "memory.written" }));
    await userEvent.click(submit);
    await waitFor(() =>
      expect(api.registerWebhook).toHaveBeenCalledWith(expect.objectContaining(scope), HOOK.url, HOOK.secret_ref, {
        types: ["memory.revised"],
        require_tag: "team:blue",
      }),
    );
    expect(await screen.findByText("team:blue")).toBeInTheDocument();
  });

  it("removes a webhook after a confirmation, off the list before the reread answers", async () => {
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Actions for ${HOOK.url}` }));
    vi.mocked(api.listWebhooks).mockImplementationOnce(() => new Promise(() => {}));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ danger: true }));
    await waitFor(() => expect(api.removeWebhook).toHaveBeenCalledWith(expect.objectContaining(scope), "w1"));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Webhook removed", "ok"));
    await waitFor(() => expect(screen.queryByText(HOOK.url)).toBeNull());
  });

  it("holds Remove while its call runs", async () => {
    vi.mocked(api.removeWebhook).mockImplementationOnce(() => new Promise(() => {}));
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Actions for ${HOOK.url}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    await waitFor(() => expect(api.removeWebhook).toHaveBeenCalled());
    await userEvent.click(screen.getByRole("button", { name: `Actions for ${HOOK.url}` }));
    expect(await screen.findByRole("menuitem", { name: "Remove" })).toHaveAttribute("aria-disabled", "true");
  });

  it("keeps one Remove held while another one answers", async () => {
    const other = { ...HOOK, webhook_id: "w2", url: "https://hooks.example.com/other" };
    vi.mocked(api.listWebhooks).mockResolvedValue({ webhooks: [HOOK, other] });
    let answer: (r: { removed: boolean }) => void = () => {};
    vi.mocked(api.removeWebhook)
      .mockImplementationOnce(() => new Promise((r) => (answer = r)))
      .mockImplementationOnce(() => new Promise(() => {}));
    render(<WebhooksSection />);
    for (const h of [HOOK, other]) {
      await userEvent.click(await screen.findByRole("button", { name: `Actions for ${h.url}` }));
      await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    }
    await waitFor(() => expect(api.removeWebhook).toHaveBeenCalledTimes(2));
    await act(async () => answer({ removed: true }));
    await userEvent.click(screen.getByRole("button", { name: `Actions for ${other.url}` }));
    expect(await screen.findByRole("menuitem", { name: "Remove" })).toHaveAttribute("aria-disabled", "true");
  });

  it("removes nothing when the confirmation is declined", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Actions for ${HOOK.url}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalled());
    expect(api.removeWebhook).not.toHaveBeenCalled();
  });

  it("says when the webhook was already removed", async () => {
    vi.mocked(api.removeWebhook).mockResolvedValueOnce({ removed: false });
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Actions for ${HOOK.url}` }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("This webhook was already removed", "info"));
  });

  it("says why each delivery did not arrive, and nothing for one that did", async () => {
    const d = (event_id: string, status: "delivered" | "dead", last_status: number, last_error: string) => ({
      event_id,
      event_type: "memory.written",
      memory_key: `k-${event_id}`,
      occurred_at: "2000-01-01 00:00:00",
      status,
      attempts: 1,
      last_status,
      last_error,
    });
    vi.mocked(api.listWebhookDeliveries).mockResolvedValueOnce({
      deliveries: [
        d("e1", "delivered", 200, ""),
        d("e2", "dead", 0, "no answer: ConnectError"),
        d("e3", "dead", 503, "the webhook was removed"),
      ],
    });
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Deliveries for ${HOOK.url}` }));
    const dialog = await screen.findByRole("dialog", { name: "Deliveries" });
    expect(await within(dialog).findByText("no answer: ConnectError")).toBeInTheDocument();
    // The worker's reason and the receiver's status, both.
    expect(within(dialog).getByText("the webhook was removed · HTTP 503")).toBeInTheDocument();
    expect(within(dialog).queryByText("HTTP 200")).toBeNull();
  });

  it("shows a refused registration in the dialog", async () => {
    vi.mocked(api.registerWebhook).mockRejectedValueOnce(new Error("secret_ref must start with the org's prefix"));
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    const dialog = await screen.findByRole("dialog", { name: "Add webhook" });
    await userEvent.type(within(dialog).getByLabelText("URL"), "https://x.example.com/h");
    await userEvent.type(within(dialog).getByLabelText("Secret variable"), "OTHER");
    await userEvent.click(within(dialog).getByRole("button", { name: "Add webhook" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("secret_ref must start");
  });

  it("shows a webhook's deliveries", async () => {
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Deliveries for ${HOOK.url}` }));
    const dialog = await screen.findByRole("dialog", { name: "Deliveries" });
    expect(await within(dialog).findByText("deploy_window")).toBeInTheDocument();
    expect(within(dialog).getByText("dead")).toBeInTheDocument();
    expect(within(dialog).getByText("6 tries")).toBeInTheDocument();
    // The receiver's answer is why it died.
    expect(within(dialog).getByText("HTTP 500")).toBeInTheDocument();
  });

  it("words a webhook holding every event, and one holding the memory events", async () => {
    // In another order, as a webhook registered with no events may hold them.
    const every: Webhook = { ...HOOK, events: [api.STATE_CHANGED, ...api.WEBHOOK_EVENTS, api.ERASURE_NOTICE] };
    const events = [...api.WEBHOOK_EVENTS].reverse();
    const memory = { ...HOOK, webhook_id: "w2", url: "https://hooks.example.com/memory", events };
    vi.mocked(api.listWebhooks).mockResolvedValue({ webhooks: [every, memory] });
    render(<WebhooksSection />);
    expect(await screen.findByText(memory.url)).toBeInTheDocument();
    expect(api.WEBHOOK_EVENTS).toHaveLength(6);
    const line = (url: string) => screen.getByText(url).nextElementSibling;
    expect(line(every.url)).toHaveTextContent(/^every event ·/);
    expect(line(memory.url)).toHaveTextContent(/^every memory event ·/);
  });

  it("offers the source event unchecked, and sends the memory events by default", async () => {
    vi.mocked(api.listWebhooks).mockResolvedValueOnce({ webhooks: [] });
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    const dialog = await screen.findByRole("dialog", { name: "Add webhook" });
    expect(within(dialog).getByRole("checkbox", { name: api.STATE_CHANGED })).not.toBeChecked();
    await userEvent.type(within(dialog).getByLabelText("URL"), "https://x.example.com/h");
    await userEvent.type(within(dialog).getByLabelText("Secret variable"), "LOOM_WEBHOOK_SECRET_ACME__X");
    await userEvent.click(within(dialog).getByRole("button", { name: "Add webhook" }));
    await waitFor(() =>
      expect(api.registerWebhook).toHaveBeenCalledWith(
        expect.objectContaining(scope),
        "https://x.example.com/h",
        "LOOM_WEBHOOK_SECRET_ACME__X",
        api.WEBHOOK_EVENTS,
      ),
    );
  });

  // Fails if a registration refused while a server still runs the release before it loses
  // the form, or is sent again.
  it("words a source event registration refused during an upgrade, keeping the form", async () => {
    vi.mocked(api.listWebhooks).mockResolvedValueOnce({ webhooks: [] });
    vi.mocked(api.registerWebhook).mockRejectedValueOnce(
      new ApiError({
        status: 503,
        code: "OVERLOADED",
        message: "Not every replica runs this version yet. Finish the rollout, then retry.",
        detail: { reason: "rollout_incomplete", retry_after_s: 30, retryable: true, category: "capacity" },
      }),
    );
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: "Add webhook" }));
    const dialog = await screen.findByRole("dialog", { name: "Add webhook" });
    await userEvent.type(within(dialog).getByLabelText("URL"), "https://x.example.com/h");
    await userEvent.type(within(dialog).getByLabelText("Secret variable"), "LOOM_WEBHOOK_SECRET_ACME__X");
    await userEvent.click(within(dialog).getByRole("checkbox", { name: api.STATE_CHANGED }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Add webhook" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(ROLLOUT_LINE);
    expect(within(dialog).getByRole("checkbox", { name: api.STATE_CHANGED })).toBeChecked();
    expect(within(dialog).getByLabelText("URL")).toHaveValue("https://x.example.com/h");
    expect(api.registerWebhook).toHaveBeenCalledTimes(1);
    expect(api.registerWebhook).toHaveBeenCalledWith(
      expect.objectContaining(scope),
      "https://x.example.com/h",
      "LOOM_WEBHOOK_SECRET_ACME__X",
      [...api.WEBHOOK_EVENTS, api.STATE_CHANGED],
    );
  });

  const sourceEvent = (event_id: string, source_id: string, previous_state: string, source_state: string) =>
    ({
      event_id,
      event_type: api.STATE_CHANGED,
      memory_key: "",
      source_id,
      previous_state,
      source_state,
      occurred_at: "2000-01-01 00:00:00",
      status: "delivered",
      attempts: 1,
      last_status: 200,
      last_error: "",
    }) satisfies WebhookDelivery;

  it("names a source event's source from one list read, with its states in badge words", async () => {
    vi.mocked(api.listWebhookDeliveries).mockResolvedValueOnce({
      deliveries: [sourceEvent("e1", "s-docs", "ok", "failed"), sourceEvent("e2", "s-gone", "failed", "ok")],
    });
    vi.mocked(listKnowledgeSources).mockResolvedValueOnce({
      sources: [{ name: "docs", source_id: "s-docs" }, { name: "old" }],
      enabled: true,
    } as KnowledgeSourceList);
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Deliveries for ${HOOK.url}` }));
    const dialog = await screen.findByRole("dialog", { name: "Deliveries" });
    expect(await within(dialog).findByText("source docs: Synced → Sync failed")).toBeInTheDocument();
    // A source no entry names, gone or answered by an older server, shows its id.
    expect(within(dialog).getByText("source s-gone: Sync failed → Synced")).toBeInTheDocument();
    expect(listKnowledgeSources).toHaveBeenCalledTimes(1);
    expect(listKnowledgeSources).toHaveBeenCalledWith(expect.objectContaining(scope), expect.anything());
  });

  it("reads no source list for a page of memory events", async () => {
    render(<WebhooksSection />);
    await userEvent.click(await screen.findByRole("button", { name: `Deliveries for ${HOOK.url}` }));
    const dialog = await screen.findByRole("dialog", { name: "Deliveries" });
    expect(await within(dialog).findByText("deploy_window")).toBeInTheDocument();
    expect(listKnowledgeSources).not.toHaveBeenCalled();
  });
});
