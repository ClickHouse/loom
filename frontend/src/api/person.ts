/**
 * A person's removal from the org (`person.remove`, server/identity/api/models_person.py): an
 * org admin's own call, which ends the person's access, erases their own namespaces and
 * answers an erasure id for each receipt.
 */
import { post } from "../api";

export interface MemoriesWrittenLeft {
  namespace: string;
  memories: number;
}

export interface PersonRemoved {
  org: string;
  /** The person, as the org stores their subject. */
  subject: string;
  org_admin_revoked: boolean;
  subjects: string[];
  sessions: number;
  tokens: number;
  grants_revoked: number;
  released: string[];
  erased_namespaces: string[];
  /** The shared namespaces the person owns, which stay the org's under their name. */
  shared_owned: string[];
  /** One per erasure, each completed, each read with erasure.status. */
  erasure_ids: string[];
  /** Null when the server could not read them. */
  memories_written_left: MemoriesWrittenLeft[] | null;
  memories_written_left_truncated: boolean;
}

/** POST /v1/person.remove: the person leaves the org; with `eraseRows` the rows filed under
 *  their user id are erased too. */
export function removePerson(org: string, subject: string, eraseRows: boolean): Promise<PersonRemoved> {
  return post<PersonRemoved>("/v1/person.remove", { org, subject, erase_rows: eraseRows });
}

/** The same call as a dry run: what the removal would revoke and erase, changing nothing,
 *  and what the real call would refuse, `eraseRows` as given. */
export function previewRemoval(org: string, subject: string, eraseRows: boolean): Promise<PersonRemoved> {
  return post<PersonRemoved>("/v1/person.remove", { org, subject, erase_rows: eraseRows, dry_run: true });
}
