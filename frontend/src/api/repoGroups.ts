// The repository groups client: an org's groups as the caller sees them, the set that
// creates a group or replaces its members, and the delete. Imported by path, so it loads
// with the page that uses it and not at boot.
import { post } from "../api";
import type { RequestOpts } from "../api";

/** The bounds of code.repo_group.set as the server holds them
 *  (tests/unit/test_dashboard_offset_limits.py keeps them equal): the name, the members and
 *  the description. */
export const GROUP_NAME_PATTERN = "^[a-z0-9][a-z0-9-]{0,62}$";
export const MIN_GROUP_MEMBERS = 2;
export const MAX_GROUP_MEMBERS = 16;
export const GROUP_DESCRIPTION_MAX = 280;

/** A repository group as one caller sees it. */
export interface RepoGroup {
  repo_group: string;
  /** The members the caller can read or request access to, in stored order. */
  members: string[];
  description: string;
  /** The caller reads every member that is still indexed. */
  readable: boolean;
  /** The caller administers every member: it may set and delete the group. */
  maintainer: boolean;
  /** Members the caller can request access to. */
  unreadable: string[];
  /** Members the caller cannot see: counted, never named. */
  hidden_members: number;
  /** Members no longer indexed; every op skips them. */
  not_indexed: number;
  /** The stored version: send it as `if_version` to replace this version only. */
  version: number;
  /** When the group last changed (ISO-8601 UTC). */
  updated_at: string;
}

export interface RepoGroupSetResult {
  group: RepoGroup;
  /** True when no group had the name. */
  created: boolean;
  added: string[];
  removed: string[];
}

export interface RepoGroupDeleteResult {
  repo_group: string;
  deleted: boolean;
  /** The members the group held, in stored order. */
  members: string[];
}

/** POST /v1/code.repo_group.list: the org's groups with a member the caller reads, by name;
 *  with `namespace`, those holding it. */
export async function listRepoGroups(org: string, namespace = "", opts: RequestOpts = {}): Promise<RepoGroup[]> {
  const body = namespace ? { org, namespace } : { org };
  const r = await post<{ groups: RepoGroup[] }>("/v1/code.repo_group.list", body, opts.signal);
  return r.groups;
}

/** POST /v1/code.repo_group.set: create the group or replace its members and description.
 *  `ifVersion` is the version the page read, 0 to create only; the server answers 409 when
 *  the group is at another version. */
export async function setRepoGroup(
  org: string,
  repoGroup: string,
  members: string[],
  description: string,
  ifVersion: number,
): Promise<RepoGroupSetResult> {
  return post<RepoGroupSetResult>("/v1/code.repo_group.set", {
    org,
    repo_group: repoGroup,
    members,
    description,
    if_version: ifVersion,
  });
}

/** POST /v1/code.repo_group.delete. */
export async function deleteRepoGroup(org: string, repoGroup: string): Promise<RepoGroupDeleteResult> {
  return post<RepoGroupDeleteResult>("/v1/code.repo_group.delete", { org, repo_group: repoGroup });
}
