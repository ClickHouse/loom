import { afterEach, describe, expect, it, vi } from "vitest";
import type { AdminBotRow } from "./admin";

// A bot's flags change only by saving the whole bot again (`replace`). The body carries every
// registration field the listing returns, so the save keeps them, and drops a flag only when
// the switch turns it off (`clear_flags`). A bot holding what the body cannot carry, its key
// or a field a later release lists, is never saved from here.
const post = vi.hoisted(() => vi.fn(async () => ({})));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { saveBotIsolatesContexts, unsavedBotFields } from "./admin";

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

  it("drops the flag on purpose", async () => {
    await saveBotIsolatesContexts({ ...row, flags: { ...row.flags!, isolates_contexts: true } }, false);
    expect(sent()).toMatchObject({ isolates_contexts: false, clear_flags: true });
  });

  it.each([
    ["signs in with its own key", { ...row, key: true, issuer: "" }],
    ["carries a flag the server cannot read", { ...row, flags: { ...row.flags!, unknown: ["later_flag"] } }],
  ])("sends nothing for a bot that %s", async (_what, bot) => {
    await expect(saveBotIsolatesContexts(bot, false)).rejects.toThrow("loom bot create --replace");
    expect(post).not.toHaveBeenCalled();
  });
});

describe("unsavedBotFields", () => {
  it("names nothing for a bot whose every field the save sends", () => {
    expect(unsavedBotFields(row)).toEqual([]);
  });

  // A later release's listing: a set field this build does not send is named, one left at
  // its default is not, and neither is what the listing shows beside the registration.
  it("names each set field the save leaves out", () => {
    const later = {
      ...row,
      quota: { rate_per_s: null, burst: null, daily_requests: 0, daily_cost_usd: 0, own: false },
      use: { requests: 3, cost_usd: 0.5 },
      updated_by: "op@example.com",
      later_uris: ["https://ci.example.com/cb"],
      later_off: false,
      later_none: [],
      flags: { ...row.flags!, unknown: ["older_word"], later_narrowing: true, later_mode: "" },
    } as AdminBotRow;
    expect(unsavedBotFields(later)).toEqual(["older_word", "later_uris", "later_narrowing"]);
  });
});
