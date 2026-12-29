// The `knowledge.composite.*` client of the Catalogue tab's Composite reads under Library →
// Sources. Each path is a literal, which the op reach census reads. The types mirror the
// server models of server/knowledge/api/models_composite.py.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type { AppliedOption } from "./knowledge";

type Ns = Pick<Identity, "org" | "namespace">;

export type CompositeState = "pending" | "approved";
export type CompositePartKind = "search" | "fetch" | "query" | "live";

/** A parameter a call of the composite passes. */
export interface CompositeParam {
  name: string;
  type: string;
  required: boolean;
  default: unknown;
  description: string;
}

/** A part, as a viewer's list answers it. */
export interface CompositePartSummary {
  id: string;
  kind: CompositePartKind;
}

/** A part, as a namespace admin's list answers it: the op it calls, the namespace it reads,
 *  its request and its bindings. */
export interface CompositePartDetail extends CompositePartSummary {
  op: string;
  namespace: string;
  request: Record<string, unknown>;
  bindings: Record<string, string>[];
}

/** One card lint finding on a text the card shows: `field` is `description`, or a parameter's `params.<i>.description` or `params.<i>.default`. */
export interface CompositeLint {
  rule: string;
  action: "refuse" | "advise";
  field: string;
  detail: string;
}

export interface CompositeEntry {
  name: string;
  digest: string;
  state: CompositeState;
  description: string;
  params: CompositeParam[];
  parts: (CompositePartDetail | CompositePartSummary)[];
  waves: string[][];
  /** A call of it, as `live.query` takes one of its `calls`. */
  example: Record<string, unknown>;
  approved_at?: string | null;
  /** A namespace admin's alone, as are `lint` and the parts' requests. */
  set_at?: string | null;
  lint?: CompositeLint[] | null;
}

export interface CompositeListOutput {
  composites: CompositeEntry[];
  truncated?: boolean;
  /** Names `include_pending` when the request asked for pending versions and the server did
   *  not take the caller as the namespace's admin. */
  applied?: AppliedOption[];
}

/** One part's validation against the op it calls. */
export interface CompositePartCheck {
  id: string;
  kind: CompositePartKind;
  op: string;
  valid: boolean;
  errors: { loc: string; msg: string }[];
}

export interface CompositeSetOutput {
  name: string;
  digest: string;
  /** Null for a dry run; else the state of the digest after the call. */
  state: CompositeState | null;
  /** Whether this call stored a new pending version. */
  stored: boolean;
  parts: CompositePartCheck[];
  waves: string[][];
  lint: CompositeLint[];
}

/** What a set sends besides the namespace: the declaration a file holds. */
export interface CompositeDeclaration {
  name: string;
  description: string;
  params?: unknown[];
  parts: unknown[];
}

export interface CompositeApproveOutput {
  name: string;
  digest: string;
  state: "approved";
  changed: boolean;
  superseded?: string | null;
}

export interface CompositeRemoveOutput {
  name: string;
  removed: string[];
}

/** The namespace's composite reads: approved ones, and pending ones with `includePending`,
 *  which the server answers to a namespace admin alone. */
export function listComposites(id: Ns, includePending: boolean, opts: RequestOpts = {}): Promise<CompositeListOutput> {
  const body = { org: id.org, namespace: id.namespace, include_pending: includePending };
  return post("/v1/knowledge.composite.list", body, opts.signal);
}

/** A dry run validates each part and stores nothing; a set stores a pending version. */
export function setComposite(
  id: Ns,
  declaration: CompositeDeclaration,
  dryRun: boolean,
  opts: RequestOpts = {},
): Promise<CompositeSetOutput> {
  const body = { ...declaration, org: id.org, namespace: id.namespace, dry_run: dryRun };
  return post("/v1/knowledge.composite.set", body, opts.signal);
}

/** Approve the version by the whole digest the person was shown. */
export function approveComposite(
  id: Ns,
  name: string,
  digest: string,
  opts: RequestOpts = {},
): Promise<CompositeApproveOutput> {
  const body = { org: id.org, namespace: id.namespace, name, digest };
  return post("/v1/knowledge.composite.approve", body, opts.signal);
}

/** With `digest`, discard that pending version; without, retire the name and its card. */
export function removeComposite(
  id: Ns,
  name: string,
  digest?: string,
  opts: RequestOpts = {},
): Promise<CompositeRemoveOutput> {
  const body = { org: id.org, namespace: id.namespace, name, ...(digest ? { digest } : {}) };
  return post("/v1/knowledge.composite.remove", body, opts.signal);
}
