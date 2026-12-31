import { act, cleanup, render, screen, waitFor, within } from "../test/rtl";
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
  role: "served",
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
  generation: 0,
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
  generation: 1,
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
    expect(api.getOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "served", expect.anything());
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
    const fallback = within(dialog).getByRole("switch", { name: "Fall back to the deployment's embedding provider" });
    expect(fallback).not.toBeChecked();
    expect(fallback).toHaveAccessibleDescription(
      "Writes are refused (503) until the endpoint answers, and background work waits, so the org's stored text never goes to the deployment's embedding provider. A search's query goes there whenever the endpoint does not serve it.",
    );
    expect(await axeViolations(dialog)).toEqual([]);
    await userEvent.type(within(dialog).getByLabelText("Endpoint URL"), "https://gpu.acme.example/v1");
    await userEvent.type(within(dialog).getByLabelText("API key"), "org-key");
    const calls = within(dialog).getByLabelText("Calls at once");
    await userEvent.clear(calls);
    await userEvent.type(calls, "8");
    await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
    await waitFor(() =>
      expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "served", {
        base_url: "https://gpu.acme.example/v1",
        api_key: "org-key",
        fallback_to_deployment: false,
        concurrency: 8,
        expected_generation: 0,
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
    await userEvent.click(
      within(dialog).getByRole("switch", { name: "Fall back to the deployment's embedding provider" }),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
    // No `api_key`: the server keeps the stored one for the same URL.
    await waitFor(() =>
      expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "served", {
        base_url: "https://gpu.acme.example/v1",
        fallback_to_deployment: true,
        concurrency: 8,
        expected_generation: 1,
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
        "served",
        {
          base_url: "https://gpu.acme.example/v1",
          fallback_to_deployment: false,
          concurrency: 8,
          expected_generation: 1,
        },
      ]);
    }
  });

  it("re-reads the route before a Test and saves nothing when another change replaced the one shown", async () => {
    const elsewhere = { ...SAVED, base_url: "https://other.acme.example/v1", fallback_to_deployment: true };
    const cases: [Route, string][] = [
      // A platform admin cleared the route.
      [{ ...UNSET, updated_by: SAVED.updated_by, updated_at: "2026-01-03T00:00:00" }, "Not set"],
      // Another org admin moved it to another URL and key.
      [elsewhere, "https://other.acme.example/v1"],
    ];
    for (const [fresh, shows] of cases) {
      vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValueOnce(SAVED).mockResolvedValueOnce(fresh);
      render(<OrgEmbeddingEndpoint />);
      await userEvent.click(await screen.findByRole("button", { name: "Test" }));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "The embedding endpoint was changed since this page read it; the panel now shows what is stored.",
      );
      expect(screen.getByText(shows)).toBeInTheDocument();
      expect(api.getOrgEmbeddingEndpoint).toHaveBeenLastCalledWith("acme", "served");
      cleanup();
    }
    expect(api.setOrgEmbeddingEndpoint).not.toHaveBeenCalled();
  });

  it("shows what is stored when the server refuses a Test, a save or a Clear of a route changed since it was read", async () => {
    const changed = new ApiError({
      status: 409,
      code: "PRECONDITION_FAILED",
      message: "the embedding route of org acme changed since it was read, so nothing was saved: read it again",
      detail: { reason: "embedding_route_changed" },
    });
    const cleared = { ...UNSET, generation: 2, updated_by: SAVED.updated_by, updated_at: SAVED.updated_at };
    const line = "The embedding endpoint was changed since this page read it; the panel now shows what is stored.";
    const actions: [string, () => Promise<void>][] = [
      ["Test", async () => userEvent.click(screen.getByRole("button", { name: "Test" }))],
      ["Clear", async () => userEvent.click(screen.getByRole("button", { name: "Clear" }))],
      [
        "Change",
        async () => {
          await userEvent.click(screen.getByRole("button", { name: "Change…" }));
          const dialog = await screen.findByRole("dialog", { name: "Change the embedding endpoint" });
          await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
        },
      ],
    ];
    for (const [name, act] of actions) {
      // The panel's read, a Test's own read, then the read after the refusal.
      vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValueOnce(SAVED);
      if (name === "Test") vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValueOnce(SAVED);
      vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValueOnce(cleared);
      vi.mocked(api.setOrgEmbeddingEndpoint).mockRejectedValueOnce(changed);
      render(<OrgEmbeddingEndpoint />);
      await screen.findByText("Verified");
      await act();
      expect(await screen.findByRole("alert")).toHaveTextContent(line);
      expect(await screen.findByText("Not set")).toBeInTheDocument();
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(vi.mocked(api.setOrgEmbeddingEndpoint).mock.lastCall?.[2]).toMatchObject({ expected_generation: 1 });
      cleanup();
    }
  });

  it("lists each verified space apart when two store under one model label", async () => {
    const errors = vi.spyOn(console, "error");
    const space = SAVED.spaces[0];
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue({
      ...SAVED,
      spaces: [space, { ...space, verified_at: null }],
    });
    render(<OrgEmbeddingEndpoint />);
    expect(await screen.findAllByText("text-embedding-3-large")).toHaveLength(2);
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/same key/);
    errors.mockRestore();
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
    await waitFor(() =>
      expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "served", {
        base_url: "",
        expected_generation: 1,
      }),
    );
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

  it("shows the content endpoint only where the deployment takes one or one is stored", async () => {
    const content: Route = { ...UNSET, role: "content", model: "bge-m3", dims: 1024 };
    let answer: (r: Route) => void = () => {};
    vi.mocked(api.getOrgEmbeddingEndpoint).mockReturnValueOnce(new Promise<Route>((resolve) => (answer = resolve)));
    const { container } = render(<OrgEmbeddingEndpoint routeRole="content" />);
    await waitFor(() => expect(api.getOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "content", expect.anything()));
    // Hidden while the first read runs, and after an answer that names no endpoint.
    expect(container).toBeEmptyDOMElement();
    await act(async () => answer({ ...content, model: "", dims: 0 }));
    expect(container).toBeEmptyDOMElement();
    cleanup();

    // A route stored before the deployment stopped taking one can still be cleared.
    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue({ ...SAVED, role: "content", model: "", dims: 0 });
    render(<OrgEmbeddingEndpoint routeRole="content" />);
    expect(await screen.findByRole("button", { name: "Clear" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Change…" })).toHaveAccessibleDescription(
      "This deployment's content embedding calls cannot go to an org's own endpoint.",
    );
    cleanup();

    vi.mocked(api.getOrgEmbeddingEndpoint).mockResolvedValue(content);
    vi.mocked(api.setOrgEmbeddingEndpoint).mockResolvedValue({ ...SAVED, role: "content", model: "bge-m3" });
    render(<OrgEmbeddingEndpoint routeRole="content" />);
    expect(await screen.findByRole("heading", { name: "Content embedding endpoint" })).toBeInTheDocument();
    expect(screen.getByText("bge-m3 (1024 dimensions)")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Set…" }));
    const dialog = await screen.findByRole("dialog", { name: "Set the content embedding endpoint" });
    const fallback = within(dialog).getByRole("switch", { name: "Fall back to the deployment's content endpoint" });
    expect(fallback).toHaveAccessibleDescription(/^Queued documents wait until the endpoint answers/);
    await userEvent.type(within(dialog).getByLabelText("Endpoint URL"), "https://gpu.acme.example/v1");
    await userEvent.click(within(dialog).getByRole("button", { name: "Test & save" }));
    await waitFor(() =>
      expect(api.setOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "content", {
        base_url: "https://gpu.acme.example/v1",
        fallback_to_deployment: false,
        concurrency: 4,
        expected_generation: 0,
      }),
    );
    expect(toast).toHaveBeenCalledWith("The content embedding endpoint of acme passed the test and is saved", "ok");
  });

  it.each([
    { role: "served" as const, heading: "Embedding endpoint", model: "text-embedding-3-large" },
    { role: "content" as const, heading: "Content embedding endpoint", model: "bge-m3" },
  ])("shows a failed $role read with its Retry and the retry running", async ({ role, heading, model }) => {
    let answer: (r: Route) => void = () => {};
    vi.mocked(api.getOrgEmbeddingEndpoint)
      .mockRejectedValueOnce(new ApiError({ status: 503, code: "UNAVAILABLE", message: "try again" }))
      .mockReturnValueOnce(new Promise<Route>((resolve) => (answer = resolve)));
    render(<OrgEmbeddingEndpoint routeRole={role} />);
    expect(await screen.findByRole("heading", { name: heading })).toBeInTheDocument();
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.getOrgEmbeddingEndpoint).toHaveBeenCalledTimes(2));
    expect(screen.getByRole("heading", { name: heading })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: `Loading the ${heading.toLowerCase()}` })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    answer({ ...UNSET, role, model });
    expect(await screen.findByText(`${model} (1024 dimensions)`)).toBeInTheDocument();
  });
});
