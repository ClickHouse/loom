import { createHash } from "node:crypto";
import { Agent, type Body, type Scope, ValidationError } from "@clickhouse/loom";
import {
  NodeOperationError,
  type FunctionsBase,
  type IExecuteFunctions,
  type INode,
  type INodeProperties,
  type ISupplyDataFunctions,
} from "n8n-workflow";

export const identityProperties: INodeProperties[] = [
  { displayName: "Organization", name: "org", type: "string", default: "", required: true },
  { displayName: "Namespace", name: "namespace", type: "string", default: "", required: true },
  { displayName: "Agent Name", name: "agent", type: "string", default: "n8n", required: true },
  {
    displayName: "User ID",
    name: "userId",
    type: "string",
    default: "",
    description:
      "The end user whose memories to read and write. Leave empty to write shared memories and recall all users allowed by the token.",
  },
];

/** The request header that marks a read the client made on its own. */
const READ_HEADER = "X-Loom-Read";
/** The nodes' build, `package.json`'s version, which replaces the SDK's own in its header:
 *  the server serves each request the defaults of the release the nodes were built for. */
const BUILD_HEADERS = { "X-Loom-SDK": "loom-n8n/0.1.0" };

function trimUserId(value: string): string {
  // Server reads also strip NEL and the four information separators.
  const isWhitespace = (character: string) =>
    character.trim() === "" || character === "\u0085" || (character >= "\u001c" && character <= "\u001f");
  let start = 0;
  let end = value.length;
  while (start < end && isWhitespace(value[start])) start++;
  while (end > start && isWhitespace(value[end - 1])) end--;
  return value.slice(start, end);
}

async function identity(context: IExecuteFunctions | ISupplyDataFunctions, item: number) {
  const credentials = await context.getCredentials("loomApi");
  const text = (name: string) => String(context.getNodeParameter(name, item)).trim();
  const userId = trimUserId(text("userId"));
  if (userId === "-") throw new Error("User ID must name a user or be empty");
  const org = text("org");
  const namespace = text("namespace");
  const name = text("agent");
  if (!org || !namespace || !name || name === "-" || name === "*") {
    throw new Error("Organization, namespace and agent name must be set");
  }
  const options = {
    baseUrl: String(credentials.baseUrl),
    apiKey: String(credentials.apiKey),
    logLevel: "off" as const,
    headers: BUILD_HEADERS,
  };
  return { org, namespace, name, options, userId: userId || undefined };
}

export async function client(context: IExecuteFunctions, item: number) {
  const { org, namespace, name, options, userId } = await identity(context, item);
  return { agent: new Agent(org, namespace, name, options), userId };
}

/** `client` and a second client of the same identity, which the chat memory reads its history through. */
export async function memoryClient(context: ISupplyDataFunctions, item: number) {
  const { org, namespace, name, options, userId } = await identity(context, item);
  return {
    agent: new Agent(org, namespace, name, options),
    // Each request marked as a read the client makes on its own.
    reader: new Agent(org, namespace, name, {
      ...options,
      headers: { ...options.headers, [READ_HEADER]: "automatic" },
    }),
    userId,
  };
}

/**
 * `memory.set` of text the workflow hands in. One refused because the token read nothing in
 * Loom and it declares nothing (422 `derivation_required` naming no namespace and no setting)
 * goes once more declaring `labels: []`, content from outside Loom; a server that never
 * refuses it is never sent the field.
 */
export async function remember(
  agent: Agent,
  body: Body<"memory.set"> & { wait_for_verdict?: boolean },
  scope: Scope,
  origin: { node: INode; itemIndex: number },
) {
  let request = body;
  for (;;) {
    try {
      return await agent.call("memory.set", request, scope);
    } catch (error) {
      if (request === body && error instanceof ValidationError) {
        const { reason, namespaces, setting } = error.detail;
        if (reason === "derivation_required" && !(Array.isArray(namespaces) && namespaces.length) && !setting) {
          const declared = { ...body, labels: [] as string[] };
          request = declared;
          continue;
        }
      }
      const failure = error instanceof Error ? error : new Error(String(error));
      throw new NodeOperationError(origin.node, failure, { itemIndex: origin.itemIndex });
    }
  }
}

/**
 * The session a Loom Chat Memory stores a conversation's turns under: a digest of the
 * conversation (`sessionId`, which the node scopes to its workflow) and its user, so another
 * workflow or user with the same Session ID has its own history.
 */
export function historySession(sessionId: string, userId: string | undefined): string {
  const digest = createHash("sha256")
    .update(JSON.stringify([userId ?? "-", sessionId]))
    .digest("hex");
  return `n8n-${digest.slice(0, 20)}`;
}

/** A workflow's conversation, as the Loom Chat Memory names it from its Session ID. */
export function conversation(workflowId: string | undefined, sessionId: string): string {
  return JSON.stringify([workflowId, sessionId]);
}

/** Whether a Loom answer carries `mirrored`: it served content read through a document's own access list. */
export function mirrored(answer: unknown): boolean {
  return (answer as { mirrored?: unknown } | null | undefined)?.mirrored === true;
}

/**
 * The conversations, by their history session (`historySession`), in which a Loom answer
 * carried `mirrored`: the Loom Chat Memory reads and saves no more turns of one.
 */
export interface Protection {
  /** Whether `session` is protected. It changes nothing. */
  isProtected(session: string): boolean;
  /** Protects `session`, where an answer carried `mirrored`; the mark of a protected one is a use. */
  protect(session: string): void;
  /** Records a use of `session`, a refused read or turn, when it is protected, so it stays protected. */
  recordUse(session: string): void;
}

// The workflow's static data key that holds the protected conversations, each with when its use
// was last recorded, in milliseconds since the epoch.
const PROTECTED = "loomProtectedConversations";

/**
 * How long a conversation stays protected after its use (a mark, or a refused read or turn) was
 * last recorded: 30 days. The static data then drops it, so it holds the conversations in use,
 * not every one the workflow ever protected.
 */
export const PROTECTION_RETENTION_MS = 30 * 24 * 60 * 60 * 1000;

/**
 * How often a protected conversation's use is recorded: at most once a day. n8n saves an active
 * workflow's static data whole when an execution that changed it ends, so of two executions that
 * overlap, the one that ends last decides what is kept. An execution that only uses a conversation
 * protected less than a day ago leaves the static data unchanged, and saves over nothing.
 */
export const PROTECTION_REFRESH_MS = 24 * 60 * 60 * 1000;

/**
 * `Protection` kept in the workflow's static data, which n8n stores with an active workflow, so
 * each later execution of the workflow, either node's, reads what an earlier one marked.
 */
export function workflowProtection(
  context: Pick<FunctionsBase, "getWorkflowStaticData">,
  now: () => number = Date.now,
): Protection {
  const data = context.getWorkflowStaticData("global");
  // The conversations protected at `at`, each with when its use was last recorded.
  const held = (at: number): Record<string, number> =>
    Object.fromEntries(
      Object.entries((data[PROTECTED] ?? {}) as Record<string, unknown>).filter(
        (entry): entry is [string, number] => typeof entry[1] === "number" && at - entry[1] < PROTECTION_RETENTION_MS,
      ),
    );
  // Record the use of `session` at `at`, unless it was recorded less than a day before, dropping
  // each conversation whose retention ended.
  const hold = (session: string, at: number, current = held(at)) => {
    const since = current[session];
    if (since !== undefined && at - since < PROTECTION_REFRESH_MS) return;
    data[PROTECTED] = { ...current, [session]: at };
  };
  return {
    isProtected: (session) => held(now())[session] !== undefined,
    protect: (session) => hold(session, now()),
    recordUse: (session) => {
      const at = now();
      const current = held(at);
      if (current[session] !== undefined) hold(session, at, current);
    },
  };
}
