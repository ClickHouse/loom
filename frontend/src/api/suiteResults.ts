// The reads behind a proposal's Suite checks: the results of the suite that covers a key
// for one content, and the cases of the revision they were recorded for. Apart from
// suites.ts: the Regression suites page loads that file, and a module two pages load is
// a chunk of its own, which the entry chunk lists by name.
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import type { SuiteCaseKind, SuiteDetail } from "./suites";

type Scope = Pick<Identity, "org" | "namespace">;

/** How one arm of a case went; `unavailable` when it could not run. */
export type SuiteOutcome = "pass" | "fail" | "unavailable";

/** One case of the result set that decides the state. */
export interface SuiteCaseResult {
  case_id: string;
  kind: SuiteCaseKind;
  /** The outcome on the published state; empty when the runner sent none. */
  baseline: SuiteOutcome | "";
  /** The outcome with the proposed content. */
  candidate: SuiteOutcome;
  /** `unavailable`: either arm could not run. `no_baseline`: the runner sent no baseline. */
  change: "fixed" | "regressed" | "same" | "unavailable" | "no_baseline";
}

export interface SuiteResults {
  /** False when no suite of the namespace covers the key: every other field is then empty. */
  covered: boolean;
  /** The suite that covers the key, and its current revision. */
  suite: string;
  revision: number;
  /** Whether an accept of the key needs the state `satisfied`; absent from a server a
   *  release behind. */
  required?: boolean;
  /** What the newest result set for this content at the current revision says. `missing`
   *  is also the state with no set, and `outdated` the state when the only sets are for
   *  other content or an earlier revision. */
  state: "satisfied" | "failed" | "missing" | "outdated" | "";
  /** Cases of the deciding set by their outcome with the proposed content. */
  passed: number;
  failed: number;
  unavailable: number;
  /** Who recorded the deciding set, what it said produced the outcomes, and when; empty
   *  and null without one. */
  runner: string;
  config: Record<string, string>;
  recorded_at: string | null;
  /** Older sets for the same content and revision, and how many of them hold a failed case. */
  earlier: number;
  earlier_failed: number;
  /** The deciding set's cases, by id; empty without one. */
  cases: SuiteCaseResult[];
  /** The current revision's cases by kind, every kind named. */
  kinds: Record<string, number>;
}

/** POST /v1/knowledge.suites.results: how the suite that covers `memoryKey` went for the
 *  content `contentSha256` names, the hash the server served with that content. */
export async function readSuiteResults(
  id: Scope,
  memoryKey: string,
  contentSha256: string,
  opts: RequestOpts = {},
): Promise<SuiteResults> {
  return post<SuiteResults>(
    "/v1/knowledge.suites.results",
    { org: id.org, namespace: id.namespace, memory_key: memoryKey, content_sha256: contentSha256 },
    opts.signal,
  );
}

/** POST /v1/knowledge.suites.get at `revision`: the cases a result set was recorded for. */
export async function getSuiteAt(
  id: Scope,
  suite: string,
  revision: number,
  opts: RequestOpts = {},
): Promise<SuiteDetail> {
  return post<SuiteDetail>(
    "/v1/knowledge.suites.get",
    { org: id.org, namespace: id.namespace, suite, revision },
    opts.signal,
  );
}
