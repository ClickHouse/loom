// An org's evidence pack (server/insights/app/compliance.py): `compliance.export` answers
// the plan, and POST /v1/compliance/pack streams the zip the plan names.
import { post } from "../api";
import { postStreaming } from "./assistantChat";

export const PACK_PATH = "/v1/compliance/pack";

/** The sections a caller selects; `read_rows` alone adds the read-audit rows file. */
export const SECTIONS = [
  "audit",
  "reads_summary",
  "erasures",
  "grants",
  "bots",
  "credentials",
  "governance",
  "residency",
  "canaries",
] as const;
export type Section = (typeof SECTIONS)[number];

export interface ComplianceExportInput {
  org: string;
  since: string;
  until: string;
  sections?: Section[];
  read_rows?: boolean;
}

export interface SectionEstimate {
  section: string;
  bytes: number;
}

export interface ComplianceExportOutput {
  org: string;
  /** The window as the pack covers it: since included, until excluded and clamped to now. */
  since: string;
  until: string;
  role: string;
  scope: string;
  /** The role's fixed sentence of what its reads leave out. */
  scope_statement: string;
  sections: SectionEstimate[];
  estimated_bytes: number;
  max_bytes: number;
  key_id: string;
  /** The route that streams the pack, and the input to post it: `until` clamped to the plan's. */
  stream: { path: string; body: ComplianceExportInput };
}

/** POST /v1/compliance.export: the pack's plan; writes nothing. */
export async function compliancePlan(
  input: ComplianceExportInput,
  signal: AbortSignal,
): Promise<ComplianceExportOutput> {
  return post("/v1/compliance.export", input, signal);
}

/** POST /v1/compliance/pack with the plan's body: the ok Response, its zip unread. */
export async function compliancePack(plan: ComplianceExportOutput, signal: AbortSignal): Promise<Response> {
  return postStreaming(PACK_PATH, plan.stream.body, {}, signal);
}
