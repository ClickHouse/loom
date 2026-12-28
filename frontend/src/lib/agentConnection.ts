import { post, type MyNamespaceEntry, type TokenCreated } from "../api";
import { type ClientId } from "./clients";
import { isCollectionName } from "./namespace";

export type AgentScope = {
  client: ClientId;
  memory: string;
  repository: string;
  save: boolean;
};

export function memoryChoices(rows: MyNamespaceEntry[]) {
  return rows.filter(
    (r) =>
      r.status === "active" &&
      r.role !== "jwt" &&
      !r.inherited &&
      (!r.kind || r.kind === "memory") &&
      !isCollectionName(r.namespace) &&
      r.namespace !== "*",
  );
}

export function connectionClaims(scope: AgentScope) {
  return [
    { namespace: scope.memory, role: scope.save ? ("writer" as const) : ("viewer" as const) },
    ...(scope.repository ? [{ namespace: scope.repository, role: "viewer" as const }] : []),
  ];
}

/** Check the mint's actual answer before putting its credential in a client setup. */
export function matchesScope(scope: AgentScope, created: TokenCreated, org: string) {
  // The mint can name the first readable space as its default even with a viewer token.
  const claims = connectionClaims(scope);
  const scoped = Object.keys(created.ns_roles);
  const single = scoped.length === 0 && created.roles.length === 1;
  const bySpace = scoped.length === claims.length && created.roles.length === 0;
  return (
    (single || bySpace) &&
    created.org === org &&
    !!created.token &&
    !created.reads_everything &&
    !created.live_accounts &&
    !created.capture_origin &&
    created.namespaces.length === claims.length &&
    claims.every(
      ({ namespace, role }, i) =>
        created.namespaces[i] === namespace &&
        (created.ns_roles[namespace] ?? (created.roles.length === 1 ? created.roles[0] : undefined)) === role,
    ) &&
    (created.saves_to == null || created.saves_to === scope.memory || (!scope.save && created.saves_to === ""))
  );
}

const reads = ["loom_memory_get", "loom_search"];
const writes = ["loom_memory_set", "loom_memory_update"];
const code = [
  "loom_code_search",
  "loom_code_read",
  "loom_code_symbol",
  "loom_code_grep",
  "loom_code_callers",
  "loom_code_impact",
];

/** A guided connection has one listing, independent of the client or a previous Advanced setup. */
export function agentConnection(scope: Pick<AgentScope, "save" | "repository">) {
  const plan = scope.repository ? (scope.save ? "project-save" : "project") : scope.save ? "notes-save" : "notes";
  const query = "toolset=recall&schema_profile=compact&connect=" + plan;
  return {
    path: "/mcp?" + query,
    tools: [...reads, ...(scope.save ? writes : []), ...(scope.repository ? code : [])],
  };
}

/** Use the dashboard session. Using the agent's token would mark its first call complete. */
export async function checkConnection(scope: Pick<AgentScope, "save" | "repository">, signal: AbortSignal) {
  const plan = agentConnection(scope);
  const response = await post<{ result?: { tools?: { name: string }[]; nextCursor?: string } }>(
    plan.path,
    { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} },
    signal,
  );
  const names = response.result?.tools?.map((t) => t.name) ?? [];
  if (response.result?.nextCursor || names.length !== plan.tools.length || !plan.tools.every((n) => names.includes(n)))
    throw new Error("The server returned different tools. Check the server version and MCP address before connecting.");
}
