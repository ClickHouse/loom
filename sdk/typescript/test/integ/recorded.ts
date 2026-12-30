/**
 * What the per-item cases share: the Loom they run against (`LOOM_BASE_URL`, `LOOM_API_KEY`), a
 * session protection handle, which the audience case binds too, and an Agent with a record of each
 * op request it sends. A case reads from the record the read mark and the `include_per_item` a
 * request carried, and whether its answer is marked `mirrored` or names a field in `ignored_args`.
 */
import { Agent } from "../../src/agent.js";
import type { AutomaticPerItem } from "../../src/per-item.js";
import { SessionProtection } from "../../src/session-protection.js";

export const baseUrl = process.env.LOOM_BASE_URL ?? "";
export const apiKey = process.env.LOOM_API_KEY ?? "";

// One op request: its op, its read mark, the include_per_item it sent ("-" for none), and its
// answer's mirrored mark and ignored_args.
export type Sent = { op: string; read: string | null; perItem: unknown; mirrored: boolean; ignored: string[] };

/** A session protection handle whose state is held in memory, one for each client. */
export function protection(): SessionProtection {
  let state: "clean" | "protected" = "clean";
  return new SessionProtection({
    read: async () => state,
    mark: async () => {
      state = "protected";
    },
  });
}

/**
 * An Agent of `org`'s `namespace` named `name`, at `setting`, whose op requests are recorded in
 * `sent` as each answer arrives. With `handle` it binds that handle and declares session
 * protection, which a deployment that holds a mirror requires of a session-content op.
 */
export function recordedAgent(
  org: string,
  namespace: string,
  name: string,
  setting: AutomaticPerItem,
  handle?: SessionProtection,
) {
  const sent: Sent[] = [];
  const fetch = async (url: string, init: RequestInit) => {
    const response = await globalThis.fetch(url, init);
    const op = new URL(url).pathname.split("/v1/").pop() ?? "";
    if (init.method === "POST" && /^[a-z_]+(\.[a-z_]+)+$/.test(op)) {
      const body = JSON.parse(String(init.body)) as Record<string, unknown>;
      const answer = response.ok
        ? ((await response.clone().json()) as { mirrored?: boolean; ignored_args?: string[] })
        : {};
      sent.push({
        op,
        read: new Headers(init.headers).get("X-Loom-Read"),
        perItem: body.include_per_item ?? "-",
        mirrored: answer.mirrored === true,
        ignored: answer.ignored_args ?? [],
      });
    }
    return response;
  };
  const agent = new Agent(org, namespace, name, {
    baseUrl,
    apiKey,
    consumer: "ts-sdk-integ",
    automaticPerItem: setting,
    fetch,
    ...(handle ? { sessionProtection: handle, declareSessionProtection: true } : {}),
  });
  return { agent, sent };
}
