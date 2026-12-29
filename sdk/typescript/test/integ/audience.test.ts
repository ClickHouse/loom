/**
 * The TypeScript leg of tests/integration/test_audience_surfaces.py, which runs it: one
 * op called through `LoomClient({ audience })`, its answer written to LOOM_AUDIENCE_OUT
 * for that test to compare with what the other surfaces answered. The test names a
 * session-content op, which a deployment that holds a mirror refuses from a client that
 * declares no session protection: the client binds a handle and declares. Skipped
 * without LOOM_AUDIENCE_OUT.
 */
import { writeFileSync } from "node:fs";
import { describe, it } from "vitest";
import { LoomClient } from "../../src/index.js";
import { protection } from "./recorded.js";

const out = process.env.LOOM_AUDIENCE_OUT ?? "";

describe.skipIf(!out)("a read for an audience", () => {
  it("answers through the client's audience option", async () => {
    const client = new LoomClient({
      baseUrl: process.env.LOOM_BASE_URL,
      apiKey: process.env.LOOM_API_KEY,
      audience: process.env.LOOM_AUDIENCE,
      sessionProtection: protection(),
      declareSessionProtection: true,
    });
    const body: unknown = JSON.parse(process.env.LOOM_AUDIENCE_BODY ?? "{}");
    const answer = await client.callRaw(process.env.LOOM_AUDIENCE_OP ?? "", body);
    writeFileSync(out, JSON.stringify(answer));
  });
});
