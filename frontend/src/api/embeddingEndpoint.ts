// The org's embedding endpoint: an org admin's own compute for the org's embedding calls,
// serving the deployment's model (docs/architecture/embedding-routes.md).
import { post, type RequestOpts } from "../api";

/** Which route (`RouteRole`): "served" stands in for the deployment's embedder, "content"
 *  for the content namespaces' own endpoint under the Postgres authority. */
export type EmbeddingRouteRole = "served" | "content";

/** What the route does now (`RouteState` in `server/identity/api/models_embedding_endpoint.py`). */
export type EmbeddingRouteState = "none" | "verified" | "not_verified" | "failing" | "held" | "gateway_required";

/** An embedding space the endpoint passed verification for. */
export interface VerifiedSpace {
  model: string;
  dims: number;
  verified_at: string | null;
}

/** The fields of `OrgEmbeddingEndpointOutput` the panel reads; never the key. */
export interface OrgEmbeddingEndpoint {
  org: string;
  role: EmbeddingRouteRole;
  base_url: string;
  has_key: boolean;
  fallback_to_deployment: boolean;
  concurrency: number;
  /** The model name the endpoint must answer as, and the width of its vectors; "" and 0
   *  while the deployment's embedder takes no route. */
  model: string;
  dims: number;
  spaces: VerifiedSpace[];
  state: EmbeddingRouteState;
  last_error: string;
  admitted_host: string;
  admitted_private: boolean;
  /** What the route moves: embedding calls only, in the server's words. */
  note: string;
  /** Moves when the route's URL, key or verified spaces change, when it is cleared and when
   *  a recheck stores a new failure: a save sends it back as `expected_generation`. */
  generation: number;
  /** The org admin who last set or cleared the route, and when. */
  updated_by: string;
  updated_at: string | null;
}

/** A save's values: `base_url` "" clears the route. `api_key` left out keeps the stored key
 *  while the URL stays the same; the others left out take the server's defaults. */
export interface EmbeddingEndpointChange {
  base_url: string;
  api_key?: string;
  fallback_to_deployment?: boolean;
  concurrency?: number;
  /** The `generation` the panel read: a route changed since refuses the save (409). */
  expected_generation?: number;
}

export function getOrgEmbeddingEndpoint(
  org: string,
  role: EmbeddingRouteRole,
  opts: RequestOpts = {},
): Promise<OrgEmbeddingEndpoint> {
  return post("/v1/org.embedding_endpoint", { org, role }, opts.signal);
}

/** Verify the endpoint against the deployment's vectors and store the route once it passes;
 *  a refusal changes nothing. An empty `base_url` clears the route and its key. */
export function setOrgEmbeddingEndpoint(
  org: string,
  role: EmbeddingRouteRole,
  change: EmbeddingEndpointChange,
): Promise<OrgEmbeddingEndpoint> {
  return post("/v1/org.set_embedding_endpoint", { org, role, ...change });
}
