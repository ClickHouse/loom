import { cleanup, render, screen } from "../test/rtl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api/embeddingEndpoint";
import type { WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { resetNamespaceRoleCache } from "../lib/namespaceRole";
import { Setup } from "./Setup";

vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listTokens: vi.fn(async () => []),
    listMine: vi.fn(async () => []),
    listCodeRepos: vi.fn(async () => []),
    listBlacklist: vi.fn(async () => ({ rows: [] })),
  };
});
vi.mock("../api/embeddingEndpoint", () => ({ getOrgEmbeddingEndpoint: vi.fn(), setOrgEmbeddingEndpoint: vi.fn() }));
vi.mock("./ModelsSettings", () => ({ ModelsSettings: () => <h2>Deployment models</h2> }));

const WAIT = { timeout: 5000 };

function seed(whoami: Partial<WhoAmI>) {
  useStore.setState({
    authed: true,
    whoami: { authenticated: true, subject: "admin@acme.example", org: "acme", roles: [], namespaces: [], ...whoami },
    myNamespaces: [],
    identity: { org: "acme", namespace: "team", agent: "loom-ui" },
    view: "setup",
  });
}

beforeEach(() => {
  window.history.replaceState(null, "", "/settings?tab=models");
  resetNamespaceRoleCache();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("{}", { status: 200 })),
  );
  vi.mocked(api.getOrgEmbeddingEndpoint).mockImplementation(async (org, role) => ({
    org,
    role,
    base_url: "",
    has_key: false,
    fallback_to_deployment: false,
    concurrency: 0,
    // No content endpoint on this deployment.
    model: role === "served" ? "text-embedding-3-large" : "",
    dims: role === "served" ? 1024 : 0,
    spaces: [],
    state: "none",
    last_error: "",
    admitted_host: "",
    admitted_private: false,
    note: "",
    generation: 0,
    updated_by: "",
    updated_at: null,
  }));
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  useStore.setState({ whoami: null, myNamespaces: null, identity: null });
});

describe("Settings › Models & keys", () => {
  it("offers an org admin on its own token the org's embedding endpoint, and not the deployment's models", async () => {
    seed({ roles: ["org_admin"], org_reach: true });
    render(<Setup />);
    expect(await screen.findByRole("tab", { name: "Models & keys" }, WAIT)).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Embedding endpoint" }, WAIT)).toBeInTheDocument();
    expect(api.getOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "served", expect.anything());
    expect(api.getOrgEmbeddingEndpoint).toHaveBeenCalledWith("acme", "content", expect.anything());
    expect(screen.queryByRole("heading", { name: "Content embedding endpoint" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Deployment models" })).toBeNull();
    expect(screen.queryByText("Deployment-wide")).toBeNull();
    expect(screen.getByText("acme")).toBeInTheDocument();
  });

  it("names both scopes in the header when the tab holds the deployment's models and the org's endpoint", async () => {
    seed({ roles: ["org_admin", "platform_admin"], org_reach: true });
    render(<Setup />);
    expect(await screen.findByRole("heading", { name: "Deployment models" }, WAIT)).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Embedding endpoint" }, WAIT)).toBeInTheDocument();
    expect(screen.getByText("Deployment-wide")).toBeInTheDocument();
    expect(screen.getByText("acme")).toBeInTheDocument();
  });

  it("offers a platform admin who opened another org the deployment's models and not that org's endpoint", async () => {
    // An org admin of ops opens acme from Admin → Orgs: their reach is over ops alone.
    seed({ org: "ops", roles: ["org_admin", "platform_admin"], org_reach: true });
    render(<Setup />);
    expect(await screen.findByRole("heading", { name: "Deployment models" }, WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Embedding endpoint" })).toBeNull();
    expect(api.getOrgEmbeddingEndpoint).not.toHaveBeenCalled();
  });

  it("offers no embedding endpoint to an org admin's scoped, delegated or third-party token, which the server refuses", async () => {
    for (const whoami of [
      { roles: ["org_admin"], ns_roles: { team: "admin" }, org_reach: false },
      { roles: ["org_admin"], delegated: true, org_reach: false },
      // A sign-in session in a third-party client: whoami answers no org admin's own reach.
      { roles: ["org_admin"], org_reach: false },
    ]) {
      seed(whoami as Partial<WhoAmI>);
      render(<Setup />);
      await screen.findByRole("tab", { name: "Tokens" }, WAIT);
      expect(screen.queryByRole("tab", { name: "Models & keys" })).toBeNull();
      cleanup();
    }
    expect(api.getOrgEmbeddingEndpoint).not.toHaveBeenCalled();
  });
});
