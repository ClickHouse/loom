// The org's identity source: the one assigned source whose identity turns load the org's
// directory (an org admin's read and change).
import { post, type RequestOpts } from "../api";

/** `server/identity/api/models_org_identity.py::OrgIdentitySourceOutput`: every field but
 *  `org` is null while no source is designated. */
export interface OrgIdentitySource {
  org: string;
  namespace: string | null;
  name: string | null;
  last_complete_turn_at: string | null;
  kept_out: number | null;
  depth_cut: number | null;
  cycle_cut: number | null;
}

export function getOrgIdentitySource(org: string, opts: RequestOpts = {}): Promise<OrgIdentitySource> {
  return post("/v1/org.identity_source", { org }, opts.signal);
}

/** Designate the source `name` of `namespace`, replacing any other. */
export function setOrgIdentitySource(org: string, namespace: string, name: string): Promise<OrgIdentitySource> {
  return post("/v1/org.set_identity_source", { org, namespace, name });
}

/** Clear the designation: the server retires what the source loaded before it answers. */
export function clearOrgIdentitySource(org: string): Promise<OrgIdentitySource> {
  return post("/v1/org.set_identity_source", { org, clear: true });
}
