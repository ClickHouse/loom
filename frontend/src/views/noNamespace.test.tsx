/** With no namespace picked (the header's "No namespace selected") the dashboard sends no op
 *  that requires one, since the server refuses a blank namespace: a view that reads only the
 *  picked namespace shows the no-namespace state, and a page that also reads the org keeps
 *  those reads while its namespace's parts say why they read nothing. */
import { Suspense } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen, within } from "../test/rtl";

vi.mock("./registry", () => ({ preloadView: vi.fn(), VIEW_LOADERS: {} }));
vi.mock("../lib/navigation", () => ({ goToSso: vi.fn(), reloadPage: vi.fn() }));

import { ViewSwitch } from "../App";
import { HeaderSearch } from "../components/HeaderSearch";
import { Header } from "../layout/Header";
import { NO_NAMESPACE_PICKED, resetNamespaceRoleCache } from "../lib/namespaceRole";
import { useNewDialogs } from "../lib/newDialogs";
import { invalidateShared } from "../lib/sharedReads";
import { type View, useStore } from "../lib/state";
import { Agents } from "./admin/Agents";
import { Audit } from "./admin/Audit";
import { Health } from "./admin/Health";
import { Setup } from "./Setup";

const ANSWER = {
  rows: [],
  entries: [],
  results: [],
  formats: [],
  workers: {},
  total: 0,
  truncated: false,
  next_cursor: null,
};
/** Answers for the ops a test needs rows from; every other op gets `ANSWER`. */
let answers: Record<string, unknown> = {};

/** Every POST /v1/{op}, with its body. */
let posts: { op: string; body: Record<string, unknown> }[] = [];
/** The POSTs that sent a blank namespace. */
const blank = () => posts.filter((p) => p.body.namespace === "");

/** Lets the reads a mount, a tab or a debounced search starts reach fetch. */
const settle = () => act(() => new Promise((r) => setTimeout(r, 300)));

beforeEach(() => {
  posts = [];
  answers = {};
  resetNamespaceRoleCache();
  invalidateShared();
  useNewDialogs.setState({ memory: false, document: false });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input instanceof Request ? input.url : input).replace(/^https?:\/\/[^/]+/, "");
      const op = path.slice("/v1/".length).split("?")[0];
      if (init?.method === "POST" && path.startsWith("/v1/")) {
        posts.push({ op, body: JSON.parse(String(init.body ?? "{}")) as Record<string, unknown> });
      }
      return new Response(JSON.stringify(answers[op] ?? ANSWER), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  // Wide enough for the header's New, which is in the More sheet below md.
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: /min-width/.test(query),
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  }));
  // An admin claim allows every namespace op, so only the missing namespace can hold a read back.
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: ["admin"], namespaces: [] },
    identity: { org: "acme", namespace: "", agent: "loom-ui" },
    deniedNamespace: null,
    myNamespaces: [],
    reachedNamespaces: [],
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

describe("with no namespace picked", () => {
  const onlyNamespace: View[] = ["skills", "graph", "admin:review_queue", "admin:policies", "admin:suites"];
  for (const view of onlyNamespace) {
    it(`${view} shows the no-namespace state and sends nothing`, async () => {
      useStore.setState({ view });
      render(
        <Suspense fallback={null}>
          <ViewSwitch view={view} />
        </Suspense>,
      );
      expect(await screen.findByRole("heading", { name: "No namespace to read" })).toBeInTheDocument();
      await settle();
      expect(posts).toEqual([]);
    });
  }

  it("Guardrails keeps an org admin's model-call switch and org rules, and lists no patterns", async () => {
    useStore.setState({
      view: "admin:guardrails",
      whoami: { authenticated: true, subject: "alice", org: "acme", roles: ["org_admin"], namespaces: [] },
    });
    answers = {
      "org.model_calls": { enabled: true, reason: "", updated_by: "", updated_at: null, locked: false, locked_by: "" },
      "extraction_policy.get": { policy: "", updated_by: "", updated_at: null },
    };
    render(
      <Suspense fallback={null}>
        <ViewSwitch view="admin:guardrails" />
      </Suspense>,
    );
    expect(await screen.findByRole("switch", { name: "Model calls" })).toBeInTheDocument();
    // The org's rules stay; the namespace's need a namespace.
    expect(await screen.findAllByLabelText(/^Rules for/)).toHaveLength(1);
    expect(screen.getByLabelText("Rules for the org")).toBeInTheDocument();
    expect(screen.getByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    await settle();
    // The org's rules name no namespace by design: `namespace` is ignored for scope `org`.
    expect(blank().filter((p) => !(p.op === "extraction_policy.get" && p.body.scope === "org"))).toEqual([]);
    expect(posts.some((p) => p.op === "org.model_calls")).toBe(true);
  });

  it("Health reads no namespace's consolidations or health, and its Namespace and Repairs tabs say why", async () => {
    const user = userEvent.setup();
    render(<Health />);
    await user.click(await screen.findByRole("tab", { name: /Namespace/ }));
    expect(await screen.findByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    // Repairs says it above its controls and on each unavailable one.
    await user.click(screen.getByRole("tab", { name: /Repairs/ }));
    expect((await screen.findAllByText(NO_NAMESPACE_PICKED)).length).toBeGreaterThan(0);
    await settle();
    expect(blank()).toEqual([]);
  });

  it("the Audit log's Exposure tab reads nothing and says why", async () => {
    const user = userEvent.setup();
    render(<Audit />);
    await user.click(await screen.findByRole("tab", { name: /Exposure/ }));
    expect(await screen.findByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    await settle();
    expect(blank()).toEqual([]);
  });

  it("Settings has no Memory tab, and a link to it reads nothing and says why", async () => {
    history.replaceState(null, "", "/settings?tab=memory");
    render(<Setup />);
    expect(await screen.findByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /Memory/ })).toBeNull();
    await settle();
    expect(blank()).toEqual([]);
  });

  it("the header search lists and searches nothing", async () => {
    const user = userEvent.setup();
    render(<HeaderSearch />);
    await user.click(screen.getByRole("combobox", { name: "Search Loom" }));
    await settle();
    await user.type(screen.getByRole("combobox", { name: "Search Loom" }), "coffee");
    await settle();
    expect(blank()).toEqual([]);
  });

  it("the header's New is unavailable and says why, so neither dialog opens", async () => {
    const user = userEvent.setup();
    render(<Header />);
    const isNew = { name: "New" };
    // Each of New's items, where New opens; a dialog that opens is closed for the next.
    const opened: string[] = [];
    for (const [item, dialog] of [
      ["Memory", "memory"],
      ["Document", "document"],
    ] as const) {
      await user.click(await screen.findByRole("button", isNew));
      const entry = screen.queryByRole("menuitem", { name: item });
      if (entry) await user.click(entry);
      await settle();
      if (useNewDialogs.getState()[dialog]) opened.push(dialog);
      act(() => useNewDialogs.setState({ memory: false, document: false }));
    }
    expect(opened).toEqual([]);
    expect(screen.getByRole("button", isNew)).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("button", isNew)).toHaveAccessibleDescription(NO_NAMESPACE_PICKED);
    expect(blank()).toEqual([]);
  });

  it("Agents' Forget is unavailable and says why, and clears nothing", async () => {
    answers = {
      "agents.connected": {
        window_hours: 24,
        rows: [
          {
            agent: "claude-code",
            ops: 3,
            namespaces_touched: 1,
            primary_namespace: "team",
            cost_usd: 0,
            last_seen: "",
          },
        ],
      },
    };
    const user = userEvent.setup();
    render(<Agents />);
    await user.click(await screen.findByRole("button", { name: "Actions for claude-code" }));
    const forget = await screen.findByRole("menuitem", { name: /Forget its memories/ });
    await user.click(forget);
    const dialog = screen.queryByRole("dialog", { name: "Forget memories" });
    if (dialog) {
      await user.type(within(dialog).getByLabelText("Type claude-code to confirm"), "claude-code");
      await user.click(within(dialog).getByRole("button", { name: "Forget memories" }));
    }
    await settle();
    expect(forget).toHaveAttribute("aria-disabled", "true");
    expect(forget).toHaveAccessibleDescription(NO_NAMESPACE_PICKED);
    expect(blank()).toEqual([]);
  });
});
