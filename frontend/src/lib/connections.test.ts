import { afterEach, describe, expect, it } from "vitest";
import { lacksSignInSession } from "./connections";
import { KEY_TOKEN } from "./sessionKeys";

const token = (claims: Record<string, unknown>) => `h.${btoa(JSON.stringify(claims)).replace(/=+$/, "")}.s`;

afterEach(() => localStorage.removeItem(KEY_TOKEN));

describe("lacksSignInSession", () => {
  // Fails if the page sends a connected-account read the server refuses for every token
  // without a sign-in session, or skips one the server would answer.
  it("is true only for a stored token that decodes and names no sign-in session", () => {
    localStorage.setItem(KEY_TOKEN, token({ sub: "reader", org: "acme", roles: ["viewer"] }));
    expect(lacksSignInSession()).toBe(true);
    localStorage.setItem(KEY_TOKEN, token({ sub: "reader", org: "acme", roles: ["viewer"], sid: "s1" }));
    expect(lacksSignInSession()).toBe(false);
    // No token (as behind a proxy) or one that does not decode: the server decides.
    localStorage.removeItem(KEY_TOKEN);
    expect(lacksSignInSession()).toBe(false);
    localStorage.setItem(KEY_TOKEN, "garbage");
    expect(lacksSignInSession()).toBe(false);
  });
});
