import { describe, expect, it } from "vitest";

// The boot writes every request still waiting, of any kind: a withdraw or a leave that skips
// lib/waitingRequests leaves its entry, and a grant made later reads as that request's approval.

const SOURCES = import.meta.glob<string>(["../**/*.{ts,tsx}", "!../**/*.test.{ts,tsx}"], {
  query: "?raw",
  import: "default",
  eager: true,
});

describe("a request ends", () => {
  it("only through lib/waitingRequests", () => {
    const calls = Object.entries(SOURCES)
      .filter(([path]) => path !== "./waitingRequests.ts" && !path.endsWith("/api/namespaces.ts"))
      .flatMap(([path, text]) =>
        [
          ...text.matchAll(/\b(cancelNamespaceRequest|leaveNamespace)\b|\/v1\/namespace\.(cancel_request|leave)\b/g),
        ].map((m) => `${path}:${text.slice(0, m.index).split("\n").length}`),
      );
    expect(Object.keys(SOURCES).length).toBeGreaterThan(50);
    expect(calls).toEqual([]);
  });
});
