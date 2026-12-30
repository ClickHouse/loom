import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api/embeddingEndpoint";
import type { OrgEmbeddingEndpoint as Route } from "../api/embeddingEndpoint";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { OrgEmbeddingEndpoint } from "./OrgEmbeddingEndpoint";

vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", () => ({ toast: vi.fn(), toastError: vi.fn(), ToastViewport: () => null }));
vi.mock("../api/embeddingEndpoint", () => ({ getOrgEmbeddingEndpoint: vi.fn(), setOrgEmbeddingEndpoint: vi.fn() }));

const NOTE =
  "Embedding calls of these namespaces go to your endpoint. The deployment's language model still reads their content and your queries.";
const UNSET: Route = {
  org: "acme",
  base_url: "",
  has_key: false,
  fallback_to_deployment: false,
  concurrency: 0,
  model: "text-embedding-3-large",
  dims: 1024,
  spaces: [],
  state: "none",
  last_error: "",
  admitted_host: "",
  admitted_private: false,
  note: NOTE,
  updated_by: "",
  updated_at: null,
};
const SAVED: Route = {
  ...UNSET,
  base_url: "https://gpu.acme.example/v1",
  has_key: true,
  concurrency: 8,
  spaces: [{ model: "text-embedding-3-large", dims: 1024, verified_at: "2026-01-02T03:04:05" }],
  state: "verified",
  updated_by: "ops@acme.example",
  updated_at: "2026-01-02T03:04:05",
};
const refused = (message: string, field = "") =>
  new ApiError({ status: 422, code: "VALIDATION_FAILED", message, detail: field ? { field } : {} });

beforeEach(() => {
  useStore.setState({ identity: { org: "acme", namespace: "team", agent: "loom-ui" } });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("OrgEmbeddingEndpoint", () => {
  it("names the model to serve and says that only embedding calls move, before any save", async () => {
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue(UNSET);
    const { container } = render(<OrgEmbeddingEndpoint />);
    expect(await screen.findByText("text-embedding-3-large (1024 dimensions)")).toBeInTheDocument();
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(screen.getByText("Not set")).toBeInTheDocument();
    expect(api.getOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", expect.anything());
    // Nothing to test or clear until a route is saved.
    expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("tests and saves the URL, key, calls at once and fallback the dialog holds, fallback off by default", async () => {
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue(UNSET);
    vi.mocked(api.setOrgEmbeddingEndpoint).mockResolvedValue(SAVED);
    render(<OrgEmbeddingEndpoint />);
    await userEvent.click(await screen.findByRole("button", { name: "Set…" }));
    const dialog = await screen.findByRole("dialog", { name: "Set the embedding endpoint" });
    expect(dialog).toHaveTextContent("must answer as text-embedding-3-large with 1024-dimension vectors");
    const fallback = within(dialog).getByRole("switch", { name: "Fall back to the deployment's provider" });
    expect(fallback).not.toBeChecked();
    expect(fallback).toHaveAccessibleDescription(/never goes to the deployment's embedding provider/);
    expect(await axeViolations(dialog)).toEqual([]);
    await userEvent.type(within(dialog).getByLabelText("Endpoint URL"), "https://gpu.acme.example/v1");
    await userEvent.type(within(dialog).getByLabelText("API key"), "org-key");
    const calls = within(dialog).getByLabelText("Calls at once");
    await userEvent.clear(calls);
    await userEvent.type(calls, "8");
    await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
    await waitFor(() =>
      expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", {
        base_url: "https://gpu.acme.example/v1",
        api_key: "org-key",
        fallback_to_deployment: false,
        concurrency: 8,
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(toast).toHaveBeenCalledWith("The embedding endpoint of acme passed the test and is saved", "ok");
    expect(screen.getByText("Verified")).toBeInTheDocument();
    expect(screen.getByText("https://gpu.acme.example/v1")).toBeInTheDocument();
    expect(screen.getByText("Stored")).toBeInTheDocument();
    expect(screen.queryByText("org-key")).toBeNull();
  });

  it("keeps the stored key when a change leaves the key blank, and shows a refusal beside the field it names", async () => {
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue(SAVED);
    vi.mocked(api.setOrgEmbeddingEndpoint)
      .mockRejectedValueOnce(refused("base_url: it must be https", "base_url"))
      .mockRejectedValueOnce(refused("the endpoint failed verification for text-embedding-3-large: answered HTTP 401"));
    render(<OrgEmbeddingEndpoint />);
    await userEvent.click(await screen.findByRole("button", { name: "Change…" }));
    const dialog = await screen.findByRole("dialog", { name: "Change the embedding endpoint" });
    expect(within(dialog).getByLabelText("API key")).toHaveAttribute("placeholder", "Stored, leave blank to keep");
    await userEvent.click(within(dialog).getByRole("switch", { name: "Fall back to the deployment's provider" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
    // No `api_key`: the server keeps the stored one for the same URL.
    await waitFor(() =>
      expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", {
        base_url: "https://gpu.acme.example/v1",
        fallback_to_deployment: true,
        concurrency: 8,
      }),
    );
    const url = within(dialog).getByLabelText("Endpoint URL");
    await waitFor(() => expect(url).toHaveAttribute("aria-invalid", "true"));
    expect(url).toHaveAccessibleDescription(
      "The API root, over https; Loom posts to its /embeddings. It must be https.",
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("answered HTTP 401");
    // A refused save changes nothing and leaves the dialog open.
    expect(screen.getByRole("dialog", { name: "Change the embedding endpoint" })).toBeInTheDocument();
  });

  it("tests the saved endpoint again by saving its stored values, and shows why it failed", async () => {
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue({
      ...SAVED,
      state: "failing",
      last_error: "the endpoint answered HTTP 503",
    });
    vi.mocked(api.setOrgEmbeddingEndpoint)
      .mockRejectedValueOnce(
        refused("the endpoint failed verification for text-embedding-3-large: no answer within 10 s"),
      )
      .mockResolvedValueOnce(SAVED);
    render(<OrgEmbeddingEndpoint />);
    expect(await screen.findByText("Failing")).toBeInTheDocument();
    expect(screen.getByText("the endpoint answered HTTP 503")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("no answer within 10 s");
    await userEvent.click(screen.getByRole("button", { name: "Test" }));
    await waitFor(() => expect(screen.getByText("Verified")).toBeInTheDocument());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(toast).toHaveBeenCalledWith("The embedding endpoint of acme passed the test", "ok");
    for (const call of vi.mocked(api.setOrgEmbeddingEndpoint).mock.calls) {
      expect(call).toEqual([
        "acme",
        { base_url: "https://gpu.acme.example/v1", fallback_to_deployment: false, concurrency: 8 },
      ]);
    }
  });

  it("clears the endpoint once confirmed, and not when declined", async () => {
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue(SAVED);
    vi.mocked(api.setOrgEmbeddingEndpoint).mockResolvedValue(UNSET);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    render(<OrgEmbeddingEndpoint />);
    await userEvent.click(await screen.findByRole("button", { name: "Clear" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(api.setOrgEmbeddingEndpoint).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(confirmAction).toHaveBeenLastCalledWith(
      expect.objectContaining({ title: "Clear the embedding endpoint of acme?", confirmLabel: "Clear", danger: true }),
    );
    await waitFor(() => expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", { base_url: "" }));
    expect(await screen.findByText("Not set")).toBeInTheDocument();
  });

  it("offers no save where the deployment's embedding calls cannot go to an org's own endpoint", async () => {
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue({ ...UNSET, model: "", dims: 0 });
    render(<OrgEmbeddingEndpoint />);
    const set = await screen.findByRole("button", { name: "Set…" });
    expect(set).toHaveAttribute("aria-disabled", "true");
    expect(set).toHaveAccessibleDescription("This deployment's embedding calls cannot go to an org's own endpoint.");
    await userEvent.click(set);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
