import { afterEach, describe, expect, it, vi } from "vitest";

// The provider's scheme is the server's default, so a setup with it sends no `scheme` key
// and a server without schemes names nothing as ignored.
const post = vi.hoisted(() => vi.fn(async () => ({})));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { configureSourcePush, schemesFor } from "./sourcePush";

const source = { org: "acme", namespace: "docs", name: "chat" };
const sent = () => post.mock.calls.map((call) => (call as unknown as [string, Record<string, unknown>])[1]);

afterEach(() => vi.clearAllMocks());

describe("schemesFor", () => {
  it("gives each kind the schemes the server serves for it", () => {
    expect(schemesFor("linear")).toEqual(["provider", "standard_webhooks"]);
    for (const kind of ["slack", "recording", "github"]) expect(schemesFor(kind)).toEqual(["standard_webhooks"]);
    for (const kind of ["gdrive", "notion"]) expect(schemesFor(kind)).toEqual(["provider"]);
    expect(schemesFor("mcp")).toEqual([]);
  });
});

describe("configureSourcePush", () => {
  it("sends scheme for Standard Webhooks alone", async () => {
    await configureSourcePush(source, true, "standard_webhooks");
    await configureSourcePush(source, true, "provider");
    await configureSourcePush(source, false);
    expect(sent()).toEqual([
      { ...source, enabled: true, scheme: "standard_webhooks" },
      { ...source, enabled: true },
      { ...source, enabled: false },
    ]);
  });

  it("refuses an answer that set up the provider's scheme in place of Standard Webhooks", async () => {
    // A server a release behind does not read `scheme`: it stores a setup of the provider's own scheme.
    post.mockResolvedValueOnce({ status: "pending", ignored_args: ["scheme"] });
    await expect(configureSourcePush(source, true, "standard_webhooks")).rejects.toThrow(
      "Not applied by this server: Standard Webhooks signing. Try again after the upgrade.",
    );
    // A setup that sent no scheme is answered as it was.
    post.mockResolvedValueOnce({ status: "pending", ignored_args: ["zz_field"] });
    await expect(configureSourcePush(source, true)).resolves.toEqual({ status: "pending", ignored_args: ["zz_field"] });
  });
});
