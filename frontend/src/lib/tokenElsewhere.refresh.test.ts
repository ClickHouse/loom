import { afterEach, describe, expect, it, vi } from "vitest";
import { useStore } from "./state";
import { tokenChangedElsewhere } from "./tokenElsewhere";

// Another tab refreshes the page's own sign-in session every hour: the page carries on with
// no read, and only a token of another session asks whoami again.

const tokens = vi.hoisted(() => {
  const b64 = (s: string) => btoa(s).replace(/=+$/, "");
  const jwt = (payload: object) => `${b64('{"alg":"HS256"}')}.${b64(JSON.stringify(payload))}.sig`;
  return {
    held: jwt({ sub: "ada", org: "dev", sid: "s1", iat: 1 }),
    refreshed: jwt({ sub: "ada", org: "dev", sid: "s1", iat: 2 }),
    otherSession: jwt({ sub: "ada", org: "dev", sid: "s2", iat: 2 }),
    stored: { now: "" },
  };
});
const whoamiWhenReady = vi.hoisted(() =>
  vi.fn(async () => ({ authenticated: true, subject: "ada", org: "dev", roles: ["ADMIN"] })),
);

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  storedToken: () => tokens.stored.now,
  ownsToken: () => true,
}));
vi.mock("./session", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./session")>()),
  whoamiWhenReady,
  sessionEndedNote: () => {},
}));
vi.mock("./sharedReads", () => ({ invalidateShared: () => {}, sharedMine: async () => [] }));

describe("tokenChangedElsewhere after a refresh in another tab", () => {
  afterEach(() => whoamiWhenReady.mockClear());

  it("reads nothing again for the same session of the same person", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "dev" }, sessionExpired: false });
    tokens.stored.now = tokens.refreshed;
    await tokenChangedElsewhere(tokens.refreshed, tokens.held);
    expect(whoamiWhenReady).not.toHaveBeenCalled();
  });

  it("asks whoami about a token of another session", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "dev" }, sessionExpired: false });
    tokens.stored.now = tokens.otherSession;
    await tokenChangedElsewhere(tokens.otherSession, tokens.held);
    expect(whoamiWhenReady).toHaveBeenCalledTimes(1);
  });

  it("asks whoami when this page's session had ended, so its card goes away", async () => {
    useStore.setState({ whoami: { authenticated: true, subject: "ada", org: "dev" }, sessionExpired: true });
    tokens.stored.now = tokens.refreshed;
    await tokenChangedElsewhere(tokens.refreshed, tokens.held);
    expect(whoamiWhenReady).toHaveBeenCalledTimes(1);
    expect(useStore.getState().sessionExpired).toBe(false);
  });
});
