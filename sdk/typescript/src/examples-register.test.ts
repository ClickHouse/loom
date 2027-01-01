// The examples that make their own namespace register it with no owner and kind `bench`,
// stop when that registration is refused, and register no namespace LOOM_NAMESPACE names;
// an empty LOOM_NAMESPACE is unset. Each example runs its steps at import, against a
// scripted server stubbed in for fetch.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthError, LoomError, ValidationError } from "./index.js";

type Call = { op: string; body: Record<string, unknown> };
type Answer = (op: string) => Response | undefined;

const REFUSED = { detail: { code: "VALIDATION_FAILED", reason: "owner_unknown" } };
// What another caller's registration of a registered name is answered.
const NOT_ADMIN = { detail: { code: "AUTH_INSUFFICIENT" } };

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

// Every op the scripted server does not answer otherwise is refused, which ends a run
// at its first step past the registration.
function serve(answer: Answer): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const op = new URL(url).pathname.replace(/^\/v1\//, "");
    calls.push({ op, body: JSON.parse((init.body as string) || "{}") });
    return answer(op) ?? json({ detail: { code: "VALIDATION_FAILED" } }, 422);
  });
  return calls;
}

const CAPABILITIES = (op: string) => (op === "ops.capabilities" ? json({ ops: [], build_commit: "test" }) : undefined);

// Loading an example transforms it on the way, which on a loaded machine takes longer
// than the default timeout; a run cut off there would send its calls to the next test.
vi.setConfig({ testTimeout: 60_000 });

// A new query loads the example again, while the SDK it imports stays the one this file
// imported, so its errors are the classes `expect` checks against.
let runs = 0;
async function run(example: string): Promise<unknown> {
  runs += 1;
  const path = new URL(`../examples/${example}/index.mjs?run=${runs}`, import.meta.url).href;
  return import(/* @vite-ignore */ path).then(
    () => undefined,
    (e: unknown) => e,
  );
}

beforeEach(() => {
  vi.stubEnv("LOOM_BASE_URL", "http://loom.test");
  vi.stubEnv("LOOM_API_KEY", "k");
  vi.stubEnv("LOOM_ORG", "acme");
  delete process.env.LOOM_NAMESPACE;
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function registers(calls: Call[]): Record<string, unknown>[] {
  return calls.filter((c) => c.op === "namespace.register").map((c) => c.body);
}

describe.each([
  ["agent-memory", ["ops.capabilities"]],
  ["built-from-page", []],
])("examples/%s", (example, before) => {
  it("registers its new namespace with no owner and stops when that is refused", async () => {
    const calls = serve((op) => (op === "namespace.register" ? json(REFUSED, 422) : CAPABILITIES(op)));
    expect(await run(example)).toBeInstanceOf(ValidationError);
    expect(calls.map((c) => c.op)).toEqual([...before, "namespace.register"]);
    const [register] = registers(calls);
    expect(register).toMatchObject({ org: "acme", owner_email: "", kind: "bench" });
    expect(String(register.namespace)).toMatch(/^ts-example-[0-9a-f]+$/);
  });

  it("registers no namespace LOOM_NAMESPACE names", async () => {
    vi.stubEnv("LOOM_NAMESPACE", "team");
    const calls = serve(CAPABILITIES);
    expect(await run(example)).toBeInstanceOf(LoomError);
    expect(registers(calls)).toEqual([]);
    expect(calls.length).toBeGreaterThan(before.length);
  });

  it("makes and registers its own namespace when LOOM_NAMESPACE is empty", async () => {
    vi.stubEnv("LOOM_NAMESPACE", "");
    const calls = serve((op) => (op === "namespace.register" ? json(REFUSED, 422) : CAPABILITIES(op)));
    expect(await run(example)).toBeInstanceOf(ValidationError);
    expect(String(registers(calls)[0]?.namespace)).toMatch(/^ts-example-[0-9a-f]+$/);
  });
});

// session-resume registers its fixed default name on every run: another caller's
// registration of it is refused with AUTH_INSUFFICIENT, and the run goes on.
describe("examples/session-resume", () => {
  const argv = process.argv;
  beforeEach(() => {
    process.argv = [argv[0], "index.mjs", "tell", "My rental car is a blue Nissan Micra"];
    vi.spyOn(process, "exit").mockImplementation((code) => {
      throw new Error(`exit ${code}`);
    });
  });
  afterEach(() => {
    process.argv = argv;
    vi.restoreAllMocks();
  });

  it("registers ts-session-resume with no owner and goes on past another caller's name", async () => {
    const calls = serve((op) => (op === "namespace.register" ? json(NOT_ADMIN, 403) : undefined));
    expect(await run("session-resume")).toBeInstanceOf(ValidationError);
    const [register] = registers(calls);
    expect(register).toMatchObject({ org: "acme", namespace: "ts-session-resume", owner_email: "", kind: "bench" });
    expect(calls.length).toBeGreaterThan(1);
  });

  it("stops at any other refusal of the registration", async () => {
    const calls = serve((op) => (op === "namespace.register" ? json(REFUSED, 422) : undefined));
    expect(await run("session-resume")).toBeInstanceOf(ValidationError);
    expect(calls.map((c) => c.op)).toEqual(["namespace.register"]);
  });

  it("stops at an authorization refusal other than another caller's name", async () => {
    const calls = serve((op) =>
      op === "namespace.register" ? json({ detail: { code: "AUTH_INVALID" } }, 401) : undefined,
    );
    expect(await run("session-resume")).toBeInstanceOf(AuthError);
    expect(calls.map((c) => c.op)).toEqual(["namespace.register"]);
  });

  it("registers no namespace LOOM_NAMESPACE names", async () => {
    vi.stubEnv("LOOM_NAMESPACE", "team");
    const calls = serve(() => undefined);
    expect(await run("session-resume")).toBeInstanceOf(LoomError);
    expect(registers(calls)).toEqual([]);
    expect(calls.length).toBeGreaterThan(0);
  });

  it("registers ts-session-resume when LOOM_NAMESPACE is empty", async () => {
    vi.stubEnv("LOOM_NAMESPACE", "");
    const calls = serve((op) => (op === "namespace.register" ? json(REFUSED, 422) : undefined));
    expect(await run("session-resume")).toBeInstanceOf(ValidationError);
    expect(registers(calls)).toMatchObject([{ namespace: "ts-session-resume", owner_email: "" }]);
  });
});
