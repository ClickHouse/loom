/**
 * An org's owner address (`org.owner.*`, server/identity/api/models_org_owner.py): the email
 * org.create named or a self-service sign-up verified, which the org's owner claim was
 * bound to. After that only the org's own admins change it, each on their own sign-in.
 */
import { post } from "../api";

export interface OrgOwner {
  org: string;
  /** Empty when the org has none. */
  owner_email: string;
}

export interface OrgOwnerSet extends OrgOwner {
  /** False when the address sent already was the org's: nothing was written. */
  changed: boolean;
}

/** POST /v1/org.owner.get: the org's owner address. */
export function getOrgOwner(org: string, signal?: AbortSignal): Promise<OrgOwner> {
  return post<OrgOwner>("/v1/org.owner.get", { org }, signal);
}

/** POST /v1/org.owner.set: a new owner address, which the server stores lowercased. */
export function setOrgOwner(org: string, ownerEmail: string): Promise<OrgOwnerSet> {
  return post<OrgOwnerSet>("/v1/org.owner.set", { org, owner_email: ownerEmail });
}
