/** With no namespace picked (the header's "No namespace selected") the dashboard sends no op
 *  that requires one, since the server refuses a blank namespace: a view that reads only the
 *  picked namespace shows the no-namespace state, and a page that also reads the org keeps
 *  those reads while its namespace's tabs say why they read nothing. */
import { Suspense } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "../test/rtl";

vi.mock("./registry", () => ({ preloadView: vi.fn(), VIEW_LOADERS: {} }));
vi.mock("../lib/navigation", () => ({ goToSso: vi.fn(), reloadPage: vi.fn() }));

import { ViewSwitch } from "../App";
import { NO_NAMESPACE_PICKED } from "../lib/callReason";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { invalidateShared } from "../lib/sharedReads";
import { type View, useStore } from "../lib/state";
import { Audit } from "./admin/Audit";
import { Health } from "./admin/Health";
import { Setup } from "./Setup";

const ANSWER = { rows: [], entries: [], workers: {}, total: 0, truncated: false, next_cursor: null };

/** Every POST /v1/{op}, with the namespace its body sent. */
let posts: { op: string; namespace: unknown }[] = [];
const blank = (...ops: string[]) => posts.filter((p) => ops.includes(p.op) && p.namespace === "");

/** Lets the reads a mount or a tab starts reach fetch. */
const settle = () => act(() => new Promise((r) => setTimeout(r, 50)));

beforeEach(() => {
  posts = [];
  resetNamespaceRoleCache();
  invalidateShared();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input instanceof Request ? input.url : input).replace(/^https?:\/\/[^/]+/, "");
      if (init?.method === "POST" && path.startsWith("/v1/")) {
        const body = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        posts.push({ op: path.slice("/v1/".length).split("?")[0], namespace: body.namespace });
      }
      return new Response(JSON.stringify(ANSWER), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
  // An admin claim allows every namespace op, so only the missing namespace can hold a read back.
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "alice", org: "acme", roles: ["admin"], namespaces: [] },
    identity: { org: "acme", namespace: "", agent: "loom-ui" },
    deniedNamespace: null,
    myNamespaces: [],
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

describe("with no namespace picked", () => {
  const onlyNamespace: View[] = [
    "skills",
    "graph",
    "admin:review_queue",
    "admin:guardrails",
    "admin:policies",
    "admin:suites",
  ];
  for (const view of onlyNamespace) {
    it(`${view} shows the no-namespace state and sends nothing`, async () => {
      useStore.setState({ view });
      render(
        <Suspense fallback={null}>
          <ViewSwitch view={view} />
        </Suspense>,
      );
      expect(await screen.findByRole("heading", { name: "No memory namespace to read" })).toBeInTheDocument();
      await settle();
      expect(posts).toEqual([]);
    });
  }

  it("Health reads no namespace's consolidations or health, and its Namespace and Repairs tabs say why", async () => {
    const user = userEvent.setup();
    render(<Health />);
    await user.click(await screen.findByRole("tab", { name: /Namespace/ }));
    expect(await screen.findByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    // Repairs says it above its controls and on each unavailable one.
    await user.click(screen.getByRole("tab", { name: /Repairs/ }));
    expect((await screen.findAllByText(NO_NAMESPACE_PICKED)).length).toBeGreaterThan(0);
    await settle();
    expect(blank("consolidations.list", "memory.health", "calibration.get", "memory.extraction_status")).toEqual([]);
  });

  it("the Audit log's Exposure tab reads nothing and says why", async () => {
    const user = userEvent.setup();
    render(<Audit />);
    await user.click(await screen.findByRole("tab", { name: /Exposure/ }));
    expect(await screen.findByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    await settle();
    expect(blank("memory.exposure_summary")).toEqual([]);
  });

  it("Settings has no Memory tab, and a link to it reads nothing and says why", async () => {
    history.replaceState(null, "", "/settings?tab=memory");
    render(<Setup />);
    expect(await screen.findByText(NO_NAMESPACE_PICKED)).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /Memory/ })).toBeNull();
    await settle();
    expect(blank("blacklist.list", "webhook.list")).toEqual([]);
  });
});
