/** The shared refusal vectors: the SDKs that map refusal reasons pick an error's class by its
 * reason first, then its code, then its HTTP status. This runs the TypeScript side of it; the
 * Python, Ruby, Go and Rust SDKs read the same file. */
import { readFileSync } from "node:fs";
import { inspect } from "node:util";
import { describe, expect, it } from "vitest";
import {
  AuthError,
  BackendUnavailable,
  DelegationRequired,
  errorFromResponse,
  LabelRefused,
  type LoomError,
  PreconditionFailed,
  ValidationError,
} from "./errors.js";
import { Transport } from "./transport.js";

interface Vector {
  name: string;
  kind: "http" | "oauth";
  status: number;
  body: { detail?: Record<string, unknown> } & Record<string, unknown>;
  expect: {
    class: string;
    reason: string;
    code: string;
    consent_link: string;
    namespaces: string[];
    terminal: boolean;
  };
}

// A missing file fails the suite: the mapping is held to this one file.
const FILE: { description: string; vectors: Vector[] } = JSON.parse(
  readFileSync(new URL("../../testdata/refusal_vectors.json", import.meta.url), "utf8"),
);
const HTTP = FILE.vectors.filter((v) => v.kind === "http");
const OWN: Record<string, new (...args: never[]) => LoomError> = { DelegationRequired, LabelRefused };

/** The class a status answers when the reason has no class of its own. */
function statusClass(status: number): new (...args: never[]) => LoomError {
  if (status >= 500) return BackendUnavailable;
  if (status === 401 || status === 403) return AuthError;
  if (status === 409) return PreconditionFailed;
  return ValidationError;
}

it("the vector file holds named vectors", () => {
  expect(FILE.description).not.toBe("");
  const names = FILE.vectors.map((v) => v.name);
  expect(new Set(names).size).toBe(names.length);
  expect(HTTP.length).toBeGreaterThan(0);
});

describe("each answer raises its class", () => {
  it.each(HTTP.map((v) => [v.name, v] as const))("%s", (_name, vector) => {
    const err = errorFromResponse("memory.set", vector.status, vector.body, "rid");
    const want = vector.expect;
    if (want.class) {
      expect(err.constructor).toBe(OWN[want.class]);
    } else {
      expect(err).toBeInstanceOf(statusClass(vector.status));
      for (const own of Object.values(OWN)) expect(err).not.toBeInstanceOf(own);
    }
    expect([err.reason, err.code, err.status]).toEqual([want.reason, want.code, vector.status]);
    expect(err instanceof DelegationRequired ? err.consentLink : "").toBe(want.consent_link);
    expect(err instanceof LabelRefused ? [...err.namespaces] : []).toEqual(want.namespaces);
    const link = vector.body.detail?.consent_link;
    if (typeof link !== "string") return;
    // What a log of the error prints: a console, an uncaught error's report, a JSON logger.
    const shown = [err.message, inspect(err), inspect(err, { showHidden: true, getters: true }), JSON.stringify(err)];
    for (const text of shown) expect(text).not.toContain(link);
    expect(err.detail).not.toHaveProperty("consent_link");
  });
});

it("reads a reason under another code as another refusal", () => {
  const err = errorFromResponse(
    "memory.set",
    403,
    { detail: { code: "AUTH_INSUFFICIENT", reason: "delegation_required" } },
    "rid",
  );
  expect(err).not.toBeInstanceOf(DelegationRequired);
  expect(err.reason).toBe("delegation_required");
  const busy = errorFromResponse(
    "memory.set",
    503,
    { detail: { code: "AUTH_INVALID", reason: "delegation_required" } },
    "rid",
  );
  expect(busy).toBeInstanceOf(BackendUnavailable);
});

describe("a terminal 401 is sent once and asks for no fresh token", () => {
  const vector = HTTP.find((v) => v.expect.terminal);
  if (!vector) throw new Error("no terminal vector");

  function setup() {
    const sent: string[] = [];
    const refused: Array<string | undefined> = [];
    const fetch = async (_url: string, init: RequestInit): Promise<Response> => {
      sent.push(new Headers(init.headers).get("Authorization") ?? "");
      return new Response(JSON.stringify(vector?.body), { status: vector?.status });
    };
    const tokenProvider = {
      token: (was?: string) => {
        refused.push(was);
        return `t${refused.length}`;
      },
    };
    const t = new Transport({ baseUrl: "http://loom.test", tokenProvider, fetch, logLevel: "off" });
    return { t, sent, refused };
  }

  it("on an op call", async () => {
    const { t, sent, refused } = setup();
    const err = await t.post("memory.set", { memory_key: "k", value: "v" }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(DelegationRequired);
    expect((err as DelegationRequired).consentLink).toBe(vector.expect.consent_link);
    expect(String(err)).not.toContain(vector.expect.consent_link);
    expect(sent).toEqual(["Bearer t1"]);
    expect(refused).toEqual([undefined]);
  });

  it("on a route", async () => {
    const { t, sent, refused } = setup();
    const err = await t.request("POST", "/mcp", { json: {} }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(DelegationRequired);
    expect(sent).toEqual(["Bearer t1"]);
    expect(refused).toEqual([undefined]);
  });
});
