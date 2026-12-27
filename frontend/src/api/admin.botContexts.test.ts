import { afterEach, describe, expect, it, vi } from "vitest";
import type { AdminBotRow } from "./admin";

// A bot's flags change only by saving the whole bot again (`replace`). The body carries every
// registration field the listing returns, so the save keeps them, and drops a flag only when
// the switch turns it off (`clear_flags`).
const post = vi.hoisted(() => vi.fn(async () => ({})));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { saveBotIsolatesContexts } from "./admin";

const row: AdminBotRow = {
  name: "b1",
  org: "acme",
  active: true,
  namespace_roles: ["team=writer"],
  key: false,
  issuer: "https://ci.example.com",
  audience: "loom",
  claims: { repository: "acme/app" },
  agent_claim: "workflow",
  jwks_uri: "",
  max_token_s: 900,
  max_agents: 10,
  max_access_token_s: 600,
  platform_admin: false,
  redirect_uris: [],
  flags: {
    read_only: false,
    grants_only: false,
    grants_only_max_role: "writer",
    acting_for: "strict",
    require_audience: true,
    unknown: [],
    delegation: "consented",
    companion_writer: "",
    declares_derivation: true,
  },
  label: "",
  audience_groups: ["group:eng"],
  reads_as: [{ label: "github", mapped: [] } as unknown as NonNullable<AdminBotRow["reads_as"]>[number]],
  reads_as_complete: true,
};

const sent = () => {
  expect(post).toHaveBeenCalledTimes(1);
  const [path, body] = post.mock.calls[0] as unknown as [string, Record<string, unknown>];
  expect(path).toBe("/v1/admin/bots.create");
  return body;
};

afterEach(() => vi.clearAllMocks());

describe("saveBotIsolatesContexts", () => {
  it("saves the bot again with every field the listing holds and the flag on", async () => {
    await saveBotIsolatesContexts(row, true);
    expect(sent()).toEqual({
      name: "b1",
      org: "acme",
      namespace_roles: ["team=writer"],
      public_key_pem: "",
      issuer: "https://ci.example.com",
      audience: "loom",
      claims: ["repository=acme/app"],
      agent_claim: "workflow",
      jwks_uri: "",
      max_token_s: 900,
      max_agents: 10,
      max_access_token_s: 600,
      platform_admin: false,
      read_only: false,
      grants_only: false,
      grants_only_max_role: "writer",
      acting_for: "strict",
      require_audience: true,
      delegation: "consented",
      redirect_uris: [],
      public_client: false,
      client_id_url: "",
      reads_as: ["github"],
      audience_groups: ["group:eng"],
      companion_writer: "",
      declares_derivation: true,
      isolates_contexts: true,
      replace: true,
      clear_flags: false,
    });
  });

  it("drops the flag on purpose, and sends the pasted key", async () => {
    await saveBotIsolatesContexts({ ...row, key: true, issuer: "" }, false, "PEM");
    const body = sent();
    expect(body).toMatchObject({ isolates_contexts: false, clear_flags: true, public_key_pem: "PEM", issuer: "" });
  });
});
