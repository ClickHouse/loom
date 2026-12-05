// The skills client, behind the `api.ts` barrel: the catalog of the skills a server holds
// and the check of a folder against its package rules.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

// ===== Skills =====

export type SkillKind = "team" | "builtin";

export interface SkillRow {
  /** The namespace that holds the skill; empty for one built into the server. */
  namespace: string;
  name: string;
  kind: SkillKind;
  description: string;
}

export interface SkillListResponse {
  skills: SkillRow[];
  /** How many skills match the kind and the search, over every page. */
  total: number;
  next_cursor: string;
}

/** POST /v1/skill.list: the skills the server holds, under the picked namespace. */
export async function listSkills(
  id: Pick<Identity, "org" | "namespace">,
  opts: { kind?: SkillKind | "all"; query?: string } & RequestOpts = {},
): Promise<SkillListResponse> {
  return post<SkillListResponse>(
    "/v1/skill.list",
    {
      org: id.org,
      namespace: id.namespace,
      // The picked namespace alone: the op's default also reads the caller's others.
      namespace_scope: "this",
      kind: opts.kind ?? "all",
      query: opts.query ?? "",
    },
    opts.signal,
  );
}

export interface SkillFileEntry {
  path: string;
  /** The file's size in UTF-8 bytes. */
  bytes: number;
  sha256: string;
  /** The file's text; empty unless the read asked for this file. */
  text: string;
}

export interface SkillDetail {
  /** False when there is no such skill, or the caller may not read it: every other field
   *  is then empty. */
  found: boolean;
  namespace: string;
  name: string;
  kind: SkillKind | "";
  description: string;
  /** What to know before reading the text: how this server serves the skill. */
  notice: string;
  /** `SKILL.md`, as stored. */
  content: string;
  /** Every other file of the skill; with a `path`, that file alone, with its text. */
  files: SkillFileEntry[];
}

/** POST /v1/skill.get: one skill with its files listed, or with `path` that one file's
 *  text. The files' text is never asked for whole. */
export async function getSkill(
  id: Pick<Identity, "org" | "namespace">,
  skill: { name: string; kind: SkillKind },
  opts: { path?: string } & RequestOpts = {},
): Promise<SkillDetail> {
  return post<SkillDetail>(
    "/v1/skill.get",
    {
      org: id.org,
      namespace: id.namespace,
      name: skill.name,
      kind: skill.kind,
      ...(opts.path ? { path: opts.path } : {}),
    },
    opts.signal,
  );
}

/** One file of a folder to check: its place in the folder and its text. */
export interface SkillFile {
  path: string;
  text: string;
}

/** A rule the folder breaks, or something a reviewer may want to read. */
export interface SkillNote {
  code: string;
  path: string;
  line: number;
  /** The file, the line and the rule in words. */
  message: string;
}

/** An operation or MCP tool the folder's text names, at its first mention. */
export interface SkillOperation {
  name: string;
  kind: "op" | "tool";
  /** Whether the serving build holds it. */
  known: boolean;
  path: string;
  line: number;
}

export interface SkillCheckResponse {
  /** Whether the package rules pass, never whether the text is safe to follow. */
  ok: boolean;
  refusals: SkillNote[];
  findings: SkillNote[];
  name: string;
  description: string;
  content_sha256: string;
  bytes: number;
  file_count: number;
  operations: SkillOperation[];
}

/** POST /v1/skill.check: the package rules a folder breaks and the operations it names.
 *  The server stores nothing. */
export async function checkSkill(
  id: Pick<Identity, "org" | "namespace">,
  files: SkillFile[],
  opts: RequestOpts = {},
): Promise<SkillCheckResponse> {
  return post<SkillCheckResponse>("/v1/skill.check", { org: id.org, namespace: id.namespace, files }, opts.signal);
}
