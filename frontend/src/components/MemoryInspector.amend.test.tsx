import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MemoryDetail, MemoryHistoryEntry, MyNamespaceEntry, WhoAmI } from "../api";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { MemoryInspector } from "./MemoryInspector";

// History's "Correct a past period": one memory.amend with the period and the corrected
// text, for a writer; the current text is kept, so the drawer reads the history again.

const HEAD: MemoryDetail = {
  found: true,
  memory_id: "m-oncall",
  value: "the on-call owner is A",
  memory_type: "semantic",
  confidence: 1,
  version: 2,
  pinned: false,
  created_at: "2030-01-01T09:00:00Z",
  updated_at: "2030-01-01T09:00:00Z",
  tags: [],
  status: "active",
  agent: "bot",
  user_id: "-",
  session_id: "-",
};

const row = (version: number): MemoryHistoryEntry => ({
  memory_id: "m-oncall",
  version,
  version_text: String(version),
  value: "the on-call owner is A",
  content_sha256: "s1",
  created_at: "2030-01-01T09:00:00Z",
  tombstoned_at: null,
  redacted_at: null,
  source_trace: "",
  confidence: 1,
  tags: [],
});

vi.mock("./Toast", () => ({
  toast: vi.fn(),
  toastError: vi.fn(),
  toastWithId: vi.fn(),
  ToastViewport: () => null,
}));

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    getMemory: vi.fn(),
    memoryHistory: vi.fn(),
    memoryRelated: vi.fn(async () => ({ results: [] })),
    memoryLineage: vi.fn(async () => ({ steps: [] })),
    getProvenance: vi.fn(async () => ({ found: false })),
    listMemories: vi.fn(async () => ({ entries: [], total: 0 })),
    conflictKeys: vi.fn(async (): Promise<string[]> => []),
    listMine: vi.fn(async () => []),
  };
});
import { getMemory, memoryHistory } from "../api";
import { toast } from "./Toast";

const identity = { org: "dev", namespace: "team", agent: "*" };
const person: WhoAmI = {
  authenticated: true,
  subject: "o@example.com",
  org: "dev",
  roles: ["USER"],
  namespaces: ["team"],
};
const grant = (role: MyNamespaceEntry["role"]): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});

/** memory.amend as the server answers it; `refusal` answers that status and code instead. */
function serve(refusal?: [number, string, string]) {
  const sent: Record<string, unknown>[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (!String(url).endsWith("/v1/memory.amend")) return Response.json({});
      sent.push(JSON.parse(String(init?.body)));
      if (refusal) {
        const [status, code, message] = refusal;
        return Response.json({ detail: { code, message } }, { status });
      }
      return Response.json({
        amended: true,
        reason: "",
        memory_key: "k",
        content_sha256: "s2",
        head_valid_from: "2030-01-15T00:00:00Z",
      });
    }),
  );
  return sent;
}

async function openHistory(role: MyNamespaceEntry["role"]) {
  resetNamespaceRoleCache();
  useStore.setState({ authed: true, whoami: person, myNamespaces: [grant(role)], identity, inspectedMemoryKey: "k" });
  render(<MemoryInspector identity={identity} memoryKey="k" onClose={() => {}} onChanged={() => {}} />);
  await userEvent.click(await screen.findByRole("button", { name: /History/ }));
  await waitFor(() => expect(memoryHistory).toHaveBeenCalled());
}

async function fill(form: HTMLElement, from: string, to: string, text: string) {
  await userEvent.type(within(form).getByLabelText("From"), from);
  await userEvent.type(within(form).getByLabelText("To (not included)"), to);
  await userEvent.type(within(form).getByLabelText("What held in that period"), text);
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  vi.mocked(getMemory).mockImplementation(async () => HEAD);
  vi.mocked(memoryHistory).mockImplementation(async () => ({ rows: [row(2), row(1)] }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null, inspectedMemoryKey: null });
});

describe("MemoryInspector correct a past period", () => {
  it("is hidden from a viewer", async () => {
    const sent = serve();
    await openHistory("viewer");
    expect(await screen.findByText("v2")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Correct a past period" })).toBeNull();
    expect(sent).toHaveLength(0);
  });

  it("sends the two instants and the text, then reads the history again", async () => {
    const sent = serve();
    await openHistory("writer");
    await userEvent.click(await screen.findByRole("button", { name: "Correct a past period" }));
    const form = await screen.findByRole("form", { name: "Correct a past period" });
    // Said before the submit: the current text is kept, and when its start moves.
    expect(form).toHaveTextContent("The current text is kept.");
    expect(form).toHaveTextContent("or the text has no known start, that start moves to the end of the period");
    expect(await axeViolations(form)).toEqual([]);
    const record = within(form).getByRole("button", { name: "Record correction" });
    expect(record).toBeDisabled();
    await fill(form, "2030-01-05T00:00:00Z", "2030-01-15T00:00:00Z", "the on-call owner was B");
    await userEvent.type(within(form).getByLabelText("Reason (optional)"), "roster fix");
    await userEvent.click(record);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Corrected the period", "ok"));
    expect(sent).toHaveLength(1);
    // The row's own identity, so a key live under several writers is not ambiguous.
    expect(sent[0]).toMatchObject({
      org: "dev",
      namespace: "team",
      agent: "bot",
      user_id: "-",
      session_id: "-",
      memory_key: "k",
      value: "the on-call owner was B",
      valid_from: "2030-01-05T00:00:00Z",
      valid_to: "2030-01-15T00:00:00Z",
      reason: "roster fix",
    });
    await waitFor(() => expect(memoryHistory).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole("form", { name: "Correct a past period" })).toBeNull());
  });

  it("shows a 422 about the period beside the dates and keeps the form", async () => {
    const message = "the span ends in the future: valid_to must not be after now";
    const sent = serve([422, "VALIDATION_FAILED", message]);
    await openHistory("writer");
    await userEvent.click(await screen.findByRole("button", { name: "Correct a past period" }));
    const form = await screen.findByRole("form", { name: "Correct a past period" });
    await fill(form, "2030-01-05T00:00:00Z", "2099-01-15T00:00:00Z", "the on-call owner was B");
    await userEvent.click(within(form).getByRole("button", { name: "Record correction" }));
    const to = within(form).getByLabelText("To (not included)");
    await waitFor(() => expect(to).toHaveAttribute("aria-invalid", "true"));
    const described = document.getElementById(to.getAttribute("aria-describedby") ?? "");
    expect(described).toHaveTextContent("the span ends in the future");
    expect(within(form).getByLabelText("What held in that period")).not.toHaveAttribute("aria-invalid");
    expect(sent).toHaveLength(1);
    expect(toast).not.toHaveBeenCalled();
    expect(memoryHistory).toHaveBeenCalledTimes(1);
  });

  it("shows a refused text beside the text", async () => {
    serve([422, "BLACKLISTED", "value matches a blacklist pattern (scope=namespace)"]);
    await openHistory("writer");
    await userEvent.click(await screen.findByRole("button", { name: "Correct a past period" }));
    const form = await screen.findByRole("form", { name: "Correct a past period" });
    await fill(form, "2030-01-05T00:00:00Z", "2030-01-15T00:00:00Z", "a refused phrase");
    await userEvent.click(within(form).getByRole("button", { name: "Record correction" }));
    const text = within(form).getByLabelText("What held in that period");
    await waitFor(() => expect(text).toHaveAttribute("aria-invalid", "true"));
    expect(within(form).getByLabelText("To (not included)")).not.toHaveAttribute("aria-invalid");
  });
});
