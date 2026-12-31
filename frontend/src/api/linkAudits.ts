// The `knowledge.links.audit` client, imported from here rather than through the `api.ts`
// barrel: only the Review queue's Link audits tab calls it.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";

/** An item a sample names: its owner, or one end of its link. A state a later server
 *  answers is shown as its own words. */
export interface LinkAuditEnd {
  address: string;
  /** Null for an entity. */
  title?: string | null;
  namespace?: string | null;
  /** live, revised (changed since the sample was drawn), gone, or unresolved (an entity). */
  state: string;
}

/** The match that asserted a sample's link, with the text around it. */
export interface LinkAuditSpan {
  start: number;
  end: number;
  text: string;
  before: string;
  after: string;
}

export interface LinkAuditSample {
  sample_id: string;
  owner: LinkAuditEnd;
  owner_revision: number;
  relation: string;
  from: LinkAuditEnd;
  to: LinkAuditEnd;
  /** Null when the owner changed since the sample was drawn (`stale`). */
  span?: LinkAuditSpan | null;
  stale: boolean;
  label: string;
}

/** One extractor version's audit: its labels, their 95% interval, the verdict against the
 *  floor and how its links are read; with `sample`, the samples to label. */
export interface LinkAudit {
  source: string;
  extractor: string;
  version: number;
  /** Null for an earlier version, whose origin the profile no longer names. */
  origin?: string | null;
  /** strong, or lead wherever links are read. */
  serving: string;
  verdict: string;
  labels: number;
  correct: number;
  incorrect: number;
  unlabelled: number;
  /** Null with no label yet. */
  lower_bound?: number | null;
  upper_bound?: number | null;
  floor: number;
  min_labels: number;
  /** More correct labels the samples you can read would need to pass; null when the
   *  version's links serve strong, when your own labels would make them strong while they
   *  serve leads (an inline rule's that pass, or a shipped rule's not below the floor, none
   *  included), or when no number of correct labels would. */
  labels_to_promote?: number | null;
  samples: LinkAuditSample[];
}

export type AuditRequest =
  | { action: "status" }
  | { action: "sample"; count: number }
  | { action: "label"; sample_id: string; label: "correct" | "incorrect" };

/** POST /v1/knowledge.links.audit (admin): the extractor's audit at the version its source's
 *  profile runs now, and with `sample` the samples to label, with `label` after labelling
 *  one. */
export async function auditLinks(
  id: Pick<Identity, "org" | "namespace">,
  source: string,
  extractor: string,
  request: AuditRequest,
  opts: RequestOpts = {},
): Promise<LinkAudit> {
  return post<LinkAudit>(
    "/v1/knowledge.links.audit",
    { org: id.org, namespace: id.namespace, source, extractor, ...request },
    opts.signal,
  );
}
