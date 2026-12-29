import type { CodeRepoSetAccessResult, CodeRepoSummary, InheritanceBlockedBy, InheritancePreview } from "../api";
import { ApiError } from "./errors";
import { creatorJoins, joinState, joinsThroughCreator, type JoinState } from "./joinActions";
import {
  feedUnfilled,
  freshnessOf,
  heldRole,
  namespaceState,
  type TrackerFreshness,
  type TrackerNamespaceState,
  type TrackerSource,
  type TrackerSourceNamespace,
} from "./trackerSources";

/**
 * A repository is one card with two facets: its code and its record, so a person looking
 * for "Acme/widgets" meets the repository once, in one vocabulary. This module
 * is the pure part: it joins `code.repos` rows and `tracker.source.list` namespaces on
 * the repository name — a tracker namespace's `repos[]` names the repositories its record
 * covers — into one card per repository, and picks the card's one primary verb. Nothing
 * here reads or renders.
 *
 * Five words, both facets: Open · Join · Request access · Withdraw
 * request · Leave. A chip or a button never says a namespace slug.
 */

export type Verb = "Open" | "Join" | "Request access" | "Withdraw request" | "Leave";

/** The facet's contents, as a person names them. */
// One noun for the linked database — a tracker (issues, PRs, incidents). "issues & PRs"
// says what one holds, never what it is called.
export const RECORD_NOUN = "tracker";

/** ONE verb per state, the same five words on both facets. `closed` and `registering`
 *  have no verb: nothing can be done from here. */
export function verbForState(st: TrackerNamespaceState): Verb | null {
  switch (st) {
    case "member":
      return "Open";
    case "open":
      return "Join";
    case "approval":
      return "Request access";
    case "pending":
      return "Withdraw request";
    default:
      return null;
  }
}

/** Where the caller stands on a branch — the one rule tracker namespaces share
 * (`lib/joinActions.ts`). The role its gate admits makes a member (`my_role`): an
 * inheriting service account's creator's role too, which a join leaves as it is and a
 * leave cannot end (`leavable`). A branch read with no role (an org-readable repository)
 * where the caller holds a grant of its own is a member too, with that grant to leave.
 * Beside that role, a request of its own may wait (`waiting`). A grant of its own on a
 * branch it does not read is `held` (a delegated token's own its gate ignores), which a
 * leave ends. A restricted branch the token does not name (`token_scope`) reads as closed:
 * no join or request admits the token there; so does any other a delegated token
 * (`delegated`) does not read, where the account that created it joins
 * (`joinsThroughCreator`). */
export function branchState(
  r: Pick<
    CodeRepoSummary,
    "my_status" | "my_role" | "join_policy" | "unreadable_reason" | "readable" | "classification"
  >,
  delegated = false,
): JoinState {
  const closed =
    r.unreadable_reason === "token_scope" || (r.readable === false && joinsThroughCreator(delegated, r.classification));
  return joinState({
    member: !!r.my_role || (leavable(r) && r.readable !== false),
    pending: r.my_status === "pending",
    held: leavable(r),
    join_policy: closed ? "closed" : r.join_policy,
  });
}

const TOKEN_SCOPE_HINT = "Restricted, and this token does not name it";
export const CREATOR_HINT = "Not joinable with this token — the account that created it joins";

/** A branch closed to a delegated token where its creator's join admits it; a branch's chip,
 *  its card's summary and a repository group's member ask this. */
export function branchCreatorJoins(b: CodeRepoSummary, delegated: boolean): boolean {
  return (
    branchState(b, delegated) === "closed" &&
    b.unreadable_reason !== "token_scope" &&
    creatorJoins(b.join_policy, b.classification, delegated)
  );
}

/** Why a closed branch takes no join, where its row says more than its rule. */
export function closedHint(b: CodeRepoSummary, delegated: boolean): string | undefined {
  if (b.unreadable_reason === "token_scope") return TOKEN_SCOPE_HINT;
  return branchCreatorJoins(b, delegated) ? CREATOR_HINT : undefined;
}

/** Whether a request of the caller's own waits on a branch where it holds no grant of its
 *  own (`my_status` pending), which Withdraw ends; an inheriting account may read the
 *  branch through its creator meanwhile. */
export function waiting(r: Pick<CodeRepoSummary, "my_status">): boolean {
  return r.my_status === "pending";
}

/** Whether the caller holds a grant of their own on a branch, which Leave ends. */
export function leavable(r: Pick<CodeRepoSummary, "my_status">): boolean {
  return r.my_status === "member";
}

/** master first, then release branches newest first, then the rest. */
// One collator per order — `localeCompare` with options builds an Intl.Collator on every
// comparison (26 ms at 4x sorting 23 repositories' branches).
const NUMERIC = new Intl.Collator(undefined, { numeric: true });
const PLAIN = new Intl.Collator();
export function branchOrder(a: Pick<CodeRepoSummary, "branch">, b: Pick<CodeRepoSummary, "branch">): number {
  const rank = (x: string) => (x === "master" || x === "main" ? 0 : /^\d/.test(x) ? 1 : 2);
  const ra = rank(a.branch),
    rb = rank(b.branch);
  if (ra !== rb) return ra - rb;
  if (ra === 1) return NUMERIC.compare(b.branch, a.branch);
  return PLAIN.compare(a.branch, b.branch);
}

/** The Code facet: one repository's branches (the `RepoGroup`, kept field-for-field so
 *  the Choose-branches and Add-branch dialogs read it). */
export interface CodeFacet {
  repo: string;
  branches: CodeRepoSummary[];
  /** The branch a first join lands on: master, else the newest. */
  primary: CodeRepoSummary;
  /** Where counts and freshness are read: the first branch you read, else primary. */
  head: CodeRepoSummary;
  restricted: boolean;
  joined: CodeRepoSummary[];
  pending: CodeRepoSummary[];
  /** open + approval: what a join or a request could still add. */
  joinable: CodeRepoSummary[];
  joinedCount: number;
  pendingCount: number;
  /** The caller maintains at least one branch, so may add one. */
  maintained: boolean;
  /** The caller is a delegated token: the facet's states are `branchState(b, delegated)`. */
  delegated: boolean;
}

export function buildCodeFacet(repo: string, list: readonly CodeRepoSummary[], delegated = false): CodeFacet {
  const branches = [...list].sort(branchOrder);
  const joined = branches.filter((b) => branchState(b) === "member");
  const pending = branches.filter((b) => branchState(b) === "pending");
  return {
    repo,
    branches,
    primary: branches[0],
    head: joined[0] ?? branches[0],
    // The class, when the server states it: a member of a restricted repository still sees
    // it as restricted, whatever their own standing.
    restricted: branches.every((b) =>
      b.classification ? b.classification === "restricted" : branchState(b) === "approval" || b.readable === false,
    ),
    joined,
    pending,
    joinable: branches.filter((b) => ["open", "approval"].includes(branchState(b, delegated))),
    joinedCount: joined.length,
    pendingCount: pending.length,
    maintained: branches.some((b) => b.my_role === "admin"),
    delegated,
  };
}

/** A record namespace is named by its scope, not its slug. */
type RecordScope = "public" | "private";

export interface RecordNamespace {
  ns: TrackerSourceNamespace;
  source: TrackerSource;
  state: TrackerNamespaceState;
  scope: RecordScope;
  /** "Public" or "Private"; the namespace name when two share a scope. */
  label: string;
  /** Closed to a delegated token where its creator's join admits it (`creatorJoins`), inside
   *  the token's claim: outside it no grant reaches a tracker namespace (`authz.delegated_role`). */
  creator: boolean;
}

/** The Tracker facet: the tracker namespace(s) whose `repos` name the repository. */
export interface RecordFacet {
  namespaces: RecordNamespace[];
  /** Distinct sources behind the namespaces, in first-seen order. */
  sources: TrackerSource[];
  /** The first source that carries counts, else null. */
  freshness: TrackerFreshness | null;
  /** That source holds nothing and no feed run was reported (`feedUnfilled`). */
  unfilled: boolean;
  /** Every source lacks a credential: nothing can be read yet. */
  unconfigured: boolean;
  restricted: boolean;
  joined: RecordNamespace[];
  pending: RecordNamespace[];
  /** Admin held (`heldRole`) on one of the namespaces. */
  maintained: boolean;
}

function scopeOf(ns: Pick<TrackerSourceNamespace, "classification">): RecordScope {
  return ns.classification === "restricted" ? "private" : "public";
}

const SCOPE_LABEL: Record<RecordScope, string> = { public: "Public", private: "Private" };

export function buildRecordFacet(
  entries: ReadonlyArray<{ ns: TrackerSourceNamespace; source: TrackerSource }>,
  delegated = false,
  claim?: readonly string[],
): RecordFacet {
  const byScope = new Map<RecordScope, number>();
  for (const e of entries) byScope.set(scopeOf(e.ns), (byScope.get(scopeOf(e.ns)) ?? 0) + 1);
  const namespaces: RecordNamespace[] = entries
    .map(({ ns, source }) => {
      const scope = scopeOf(ns);
      const state = namespaceState(ns, delegated);
      const claimed = !claim || claim.includes("*") || claim.includes(ns.namespace);
      return {
        ns,
        source,
        state,
        scope,
        label: (byScope.get(scope) ?? 0) > 1 ? ns.namespace : SCOPE_LABEL[scope],
        creator: state === "closed" && claimed && creatorJoins(ns.join_policy, ns.classification, delegated),
      };
    })
    // Public before private; then by name so the order is stable.
    .sort((a, b) =>
      a.scope === b.scope ? a.ns.namespace.localeCompare(b.ns.namespace) : a.scope === "public" ? -1 : 1,
    );
  const sources: TrackerSource[] = [];
  for (const e of entries) if (!sources.includes(e.source)) sources.push(e.source);
  const configured = sources.filter((s) => s.configured && s.breaker.state !== "unconfigured");
  const counted = sources.find((s) => freshnessOf(s) !== null);
  return {
    namespaces,
    sources,
    freshness: counted ? freshnessOf(counted) : null,
    unfilled: counted !== undefined && feedUnfilled(counted),
    unconfigured: sources.length > 0 && configured.length === 0,
    restricted: namespaces.length > 0 && namespaces.every((n) => n.scope === "private"),
    joined: namespaces.filter((n) => n.state === "member"),
    pending: namespaces.filter((n) => n.state === "pending"),
    maintained: namespaces.some((n) => heldRole(n.ns) === "admin"),
  };
}

export interface RepositoryCard {
  /** The header: `Org/repo` as configured, or as the record declares it. */
  repo: string;
  /** Tells the card from every other: its repository (`repositoryOf`), else its name. */
  id: string;
  /** Set where another card of the same name is of another organization. */
  sharedOrg?: string;
  /** The remote's address, set where another card of the same name is of the same organization. */
  sharedKey?: string;
  /** What the card and its menus are called: `repo`, then `sharedOrg` and `sharedKey`. */
  name: string;
  code: CodeFacet | null;
  record: RecordFacet | null;
  /** Every facet namespace needs a maintainer's approval (or is closed). */
  restricted: boolean;
  /** The caller maintains a facet namespace: the Settings disclosure renders. */
  maintained: boolean;
  joinedCount: number;
  pendingCount: number;
}

const norm = (repo: string) => repo.trim().toLowerCase();

/**
 * The repository a row is of: its organization, name (case-blind) and `repo_key`. A row
 * without a key (unreadable, or an older server's) goes with the one key `rows` list for its
 * organization and name, else with the others that have none.
 */
export function repositoryOf(rows: readonly CodeRepoSummary[]): (r: CodeRepoSummary) => string {
  const named = (r: CodeRepoSummary) => JSON.stringify([r.org, norm(r.repo)]);
  const keys = new Map<string, Set<string>>();
  for (const r of rows) if (r.repo_key) keys.set(named(r), (keys.get(named(r)) ?? new Set()).add(r.repo_key));
  return (r) => {
    const listed = keys.get(named(r));
    const key = r.repo_key || (listed?.size === 1 ? [...listed][0] : "");
    return JSON.stringify([r.org, norm(r.repo), key]);
  };
}

/**
 * One card per repository (`repositoryOf`). A tracker namespace joins every card whose name
 * its `repos[]` lists; a namespace naming no configured repository gets a record-only card
 * headed by the name it declares (or by its source's name when it declares none).
 */
export function buildCards(
  repos: readonly CodeRepoSummary[],
  sources: readonly TrackerSource[],
  delegated = false,
  /** whoami's `namespaces`: the token's claim. */
  claim?: readonly string[],
): RepositoryCard[] {
  // By repository name, then by repository.
  const idOf = repositoryOf(repos);
  const codeBy = new Map<string, Map<string, CodeRepoSummary[]>>();
  for (const r of repos) {
    const k = norm(r.repo);
    const id = idOf(r);
    const named = codeBy.get(k) ?? new Map<string, CodeRepoSummary[]>();
    named.set(id, [...(named.get(id) ?? []), r]);
    codeBy.set(k, named);
  }
  const recordBy = new Map<
    string,
    { repo: string; entries: Array<{ ns: TrackerSourceNamespace; source: TrackerSource }> }
  >();
  const attach = (repo: string, ns: TrackerSourceNamespace, source: TrackerSource) => {
    const k = norm(repo);
    const e = recordBy.get(k) ?? { repo, entries: [] };
    if (!e.entries.some((x) => x.ns.namespace === ns.namespace)) e.entries.push({ ns, source });
    recordBy.set(k, e);
  };
  for (const s of sources) {
    for (const ns of s.namespaces) {
      if (ns.repos.length === 0) attach(s.name, ns, s);
      for (const repo of ns.repos) attach(repo, ns, s);
    }
  }
  const keys = new Set([...codeBy.keys(), ...recordBy.keys()]);
  const cards: RepositoryCard[] = [];
  for (const k of keys) {
    const r = recordBy.get(k);
    const namesakes: RepositoryCard[] = [];
    for (const [id, rows] of codeBy.get(k) ?? [[k, null] as const]) {
      const repo = rows?.[0].repo ?? r?.repo;
      if (repo === undefined) continue;
      const code = rows ? buildCodeFacet(repo, rows, delegated) : null;
      const record = r ? buildRecordFacet(r.entries, delegated, claim) : null;
      const joinedCount = (code?.joinedCount ?? 0) + (record?.joined.length ?? 0);
      const pendingCount = (code?.pendingCount ?? 0) + (record?.pending.length ?? 0);
      const facets = [code ? code.restricted : null, record ? record.restricted : null].filter(
        (x): x is boolean => x !== null,
      );
      namesakes.push({
        repo,
        id,
        name: repo,
        code,
        record,
        restricted: facets.length > 0 && facets.every(Boolean),
        maintained: (code?.maintained ?? false) || (record?.maintained ?? false),
        joinedCount,
        pendingCount,
      });
    }
    // Cards of one name each say what tells them apart.
    for (const card of namesakes.length > 1 ? namesakes : []) {
      const org = card.code?.head.org;
      if (namesakes.some((o) => o.code?.head.org !== org)) card.sharedOrg = org;
      if (namesakes.some((o) => o !== card && o.code?.head.org === org))
        card.sharedKey = card.code?.branches.find((b) => b.repo_key)?.repo_key;
      card.name = [card.repo, card.sharedOrg && `organization ${card.sharedOrg}`, card.sharedKey]
        .filter(Boolean)
        .join(", ");
    }
    cards.push(...namesakes);
  }
  // Repositories you read first, then the ones you can join at once, then by name.
  return cards.sort(
    (a, b) =>
      (b.joinedCount > 0 ? 1 : 0) - (a.joinedCount > 0 ? 1 : 0) ||
      (a.restricted ? 1 : 0) - (b.restricted ? 1 : 0) ||
      a.repo.localeCompare(b.repo),
  );
}

/** The header's one primary button. */
interface PrimaryAction {
  verb: Exclude<Verb, "Leave">;
  branch?: CodeRepoSummary;
  record?: RecordNamespace;
}

function codeTarget(code: CodeFacet, st: JoinState): CodeRepoSummary | undefined {
  if (branchState(code.primary, code.delegated) === st) return code.primary;
  return code.branches.find((b) => branchState(b, code.delegated) === st);
}

/** Why a branch keeps its own readers, as its inheritance line ends. */
const KEEPS_OWN_BECAUSE: Record<Exclude<InheritanceBlockedBy, "">, string> = {
  field: "set not to take them",
  undecided: "waits for the code-repos refresher to decide it",
  classification: "classified differently",
  join_policy: "stricter join rule",
  unknown: "could not be read; reload",
  several_trunks: "more than one entry could be the repository's trunk",
  newer_trunk: "its trunk was added after it",
};

/** `field` with no value set: a restricted operator entry the rule gives false. */
const RESTRICTED_BY_RULE = "restricted, and not set to take them";

/**
 * The line a branch row shows about its trunk's readers, or null on a trunk and on a row
 * the server sent no inheritance for.
 */
export function inheritanceLine(
  b: Pick<CodeRepoSummary, "inheritance" | "inheritance_blocked_by" | "inherits_trunk_access">,
): string | null {
  switch (b.inheritance) {
    case "inherits":
      return "Takes the trunk's readers";
    case "from_upgrade":
      return "Will take the trunk's readers once the upgrade completes";
    case "off": {
      const blocked = b.inheritance_blocked_by;
      const why =
        blocked === "field" && b.inherits_trunk_access == null
          ? RESTRICTED_BY_RULE
          : blocked
            ? KEEPS_OWN_BECAUSE[blocked]
            : "";
      return why ? `Keeps its own readers: ${why}` : "Keeps its own readers";
    }
    default:
      return null;
  }
}

/** Why a branch's Inherit trunk access switch is off and disabled, when a grant would lift
 *  it: only the `field` block, on a restricted repository. Other blocks have the reason line. */
export const INHERIT_NEEDS_GRANT = "Only an org admin with a direct admin grant on this branch can turn this on";

/** What a change of the trunk's access reaches, as the trunk's controls say it: every
 *  branch that takes the trunk's readers, and for a restriction also a branch set to take
 *  them that a stricter join rule alone keeps apart, which is restricted and keeps its rule
 *  where that is stricter than the one written. */
export const TRUNK_CHANGE_REACHES =
  "Applies to the trunk and every branch that takes its readers. Restricting the trunk also restricts a branch set to take its readers that only a stricter join rule keeps apart.";

/** The repository's trunk among the listed rows: the one the server names its own
 *  `trunk_namespace`, whose access change reaches its branches (`TRUNK_CHANGE_REACHES`).
 *  None where the trunk is not listed, the repository has none or the server does not say:
 *  each branch then has controls of its own. */
export function trunkOf(facet: Pick<CodeFacet, "branches">): CodeRepoSummary | undefined {
  return facet.branches.find((b) => b.readable !== false && !!b.namespace && b.trunk_namespace === b.namespace);
}

/** The listed branches of the trunk `trunk` that take its readers, which a change of the
 *  trunk's access reaches. */
export function takesTrunkReaders(branches: readonly CodeRepoSummary[], trunk: string): CodeRepoSummary[] {
  return branches.filter(
    (b) => b.namespace !== trunk && b.trunk_namespace === trunk && !!b.inheritance && b.inheritance !== "off",
  );
}

/** The listed branches of the trunk `trunk` that keep their own readers. A change of the
 *  trunk's access leaves them, except a restriction, which also restricts one set to take
 *  the trunk's readers that a stricter join rule alone keeps apart. */
export function keepsOwnReaders(branches: readonly CodeRepoSummary[], trunk: string): CodeRepoSummary[] {
  return branches.filter((b) => b.namespace !== trunk && b.trunk_namespace === trunk && b.inheritance === "off");
}

/**
 * Whether the person may flip a branch's Inherit trunk access switch, and the note a
 * disabled one carries: off is the branch admin's; on, the branch admin's on a standard
 * repository and `may_turn_on_inheritance` on a restricted one.
 */
export function inheritSwitch(
  b: Pick<
    CodeRepoSummary,
    | "my_role"
    | "classification"
    | "inherits_trunk_access"
    | "inheritance"
    | "inheritance_blocked_by"
    | "may_turn_on_inheritance"
  >,
): { on: boolean; enabled: boolean; note: string } {
  const on = b.inheritance === "inherits" || b.inheritance === "from_upgrade";
  if (b.my_role !== "admin") return { on, enabled: false, note: "" };
  if (on) return { on, enabled: true, note: "" };
  if (b.inheritance_blocked_by !== "field") return { on, enabled: false, note: "" };
  if (b.classification !== "restricted" || b.may_turn_on_inheritance) return { on, enabled: true, note: "" };
  return { on, enabled: false, note: INHERIT_NEEDS_GRANT };
}

/** The dialog sentence before a restricted branch takes its trunk's readers. The count is
 *  of every subject with a direct grant on the trunk, service accounts included. */
export function inheritancePreviewMessage(branch: string, preview: InheritancePreview, changed: boolean): string {
  const n = preview.direct_grant_holders;
  const holders = n === 1 ? "person or account" : "people and accounts";
  const who = `${n} ${holders} with a direct grant on the trunk ${preview.trunk} would read ${branch}.`;
  return changed ? `The trunk's readers changed since the last preview. ${who}` : who;
}

/** A join rule's strictness, least first, as the server ranks it. */
const JOIN_RANK: Readonly<Record<string, number>> = { open: 0, approval: 1, closed: 2 };

/** What a failed trunk change that opens or loosens access adds to its error: the server
 *  writes the trunk first, so one it cut short can leave a branch it had not reached
 *  narrower than the trunk, which then keeps its own readers, and sending the change again
 *  leaves that branch as it is. */
export const WIDENING_CUT_SHORT =
  "Where the trunk changed, a branch the change had not reached now keeps its own readers and is listed apart: change it on its own row.";

/** Whether a trunk change to `classification` and `join_policy` that failed with `e` opened
 *  or loosened the trunk `trunk` (by its access as listed) and failed on the server's side,
 *  which may have written the trunk alone. */
export function wideningCutShort(
  trunk: Pick<CodeRepoSummary, "classification" | "join_policy">,
  classification: string,
  join_policy: string,
  e: unknown,
): boolean {
  if (!(e instanceof ApiError) || e.status < 500) return false;
  const was = trunk.classification === "restricted" ? "restricted" : "standard";
  if (was === "restricted" && classification === "standard") return true;
  const now = JOIN_RANK[String(trunk.join_policy ?? "")];
  return classification === was && now !== undefined && JOIN_RANK[join_policy] < now;
}

/** Whether a confirm was refused because the trunk's grants changed since its preview. */
export function previewChanged(e: unknown): boolean {
  return e instanceof ApiError && e.status === 409 && e.detail.reason === "preview_changed";
}

/** The toast after an access change on `b`: a trunk call names how many branches it changed. */
export function accessChangeSummary(
  b: Pick<CodeRepoSummary, "repo" | "branch">,
  out: Pick<CodeRepoSetAccessResult, "classification" | "join_policy" | "applied_to" | "inheritance_turned_off">,
  trunk: boolean,
): string {
  const head = `${b.repo}${trunk ? "" : ` @ ${b.branch}`}: ${out.classification}, ${out.join_policy}`;
  const follows = "every process follows within a minute";
  if (out.inheritance_turned_off) return `${head} — ${b.branch} no longer takes its trunk's readers; ${follows}`;
  if (!trunk) return `${head}; ${follows}`;
  // A server without branch inheritance changed the trunk alone.
  if (out.applied_to === undefined) return `${head} — branches were not changed; repeat once the upgrade completes`;
  const n = out.applied_to.length;
  // A restriction also changes a branch that keeps its own, stricter join rule.
  const also = n ? ` and the ${n} ${n === 1 ? "branch" : "branches"} it changed` : "";
  return `${head} — the trunk${also}; ${follows}`;
}

/**
 * Open when they read something (code first, then the record); else the
 * first facet the person cannot yet read — Join beats Request access, code
 * beats record; else Withdraw request on a pending one; else nothing.
 */
export function primaryAction(card: Pick<RepositoryCard, "code" | "record">): PrimaryAction | null {
  const { code, record } = card;
  const rec = (st: TrackerNamespaceState) => record?.namespaces.find((n) => n.state === st);
  const readBranch = code?.joined[0];
  if (readBranch) return { verb: "Open", branch: readBranch };
  const readRecord = rec("member");
  if (readRecord) return { verb: "Open", record: readRecord };
  for (const [st, verb] of [
    ["open", "Join"],
    ["approval", "Request access"],
    ["pending", "Withdraw request"],
  ] as const) {
    const b = code ? codeTarget(code, st) : undefined;
    if (b) return { verb, branch: b };
    const r = rec(st);
    if (r) return { verb, record: r };
  }
  return null;
}

/** The caller maintains the repository but this token does not name it:
 *  say so (`unreadable_reason`). The UI never offers to adopt a repository: whoever adds
 * one is its maintainer, and an indexer-registered one
 *  gets its first maintainer from an operator. */
export function maintainsOutOfScope(b: { unreadable_reason?: string | null; my_role?: string }): boolean {
  return b.unreadable_reason === "token_scope" && b.my_role === "admin";
}

export const OUT_OF_SCOPE_MAINTAINER = "Sign in again — a fresh login names the repositories you maintain.";

/** What a retirement of an index the deployment's configuration lists adds: it stays
 *  retired, and the entry is the operator's to remove. */
export const CONFIGURED_NOTE =
  "The deployment config still lists this index: it stays retired, its mirror stays the operator's, and an operator should remove its entry there.";

/** The confirmation of a retirement; `again` names what adding back re-indexes. */
export function retireMessage(
  r: Pick<CodeRepoSummary, "namespace" | "source">,
  again: "branch" | "repository",
): string {
  const base = `The index ${r.namespace} is retired now: its readers are refused from this moment, the index and the memories and documents Loom stores in its namespace are erased in the background (Holds and erasures → Erasures)${r.source === "registry" ? ", and the mirror goes if no other branch uses it" : ""}. This cannot be undone; adding the ${again} again re-indexes from scratch.`;
  return r.source === "registry" ? base : `${base} ${CONFIGURED_NOTE}`;
}

type RetiredBranch = Pick<CodeRepoSummary, "namespace" | "branch" | "source">;

/** The confirmation of a repository's retirement: it names every branch's namespace. */
export function retireAllMessage(repo: string, branches: readonly RetiredBranch[]): string {
  const names = branches.map((b) => `${b.namespace} (${b.branch})`).join(", ");
  const base = `Every branch of ${repo} you maintain is retired now: ${names}. Their readers are refused from this moment, the index and the memories and documents Loom stores in their namespaces are erased in the background (Holds and erasures → Erasures), and a mirror Loom made goes once no branch uses it. This cannot be undone; adding the repository again re-indexes from scratch.`;
  const configured = branches.some((b) => b.source !== "registry");
  return configured
    ? `${base} The deployment config lists some of them: the server may refuse one whose namespace is not the index's own, the rest stay retired, and an operator should remove their entries there.`
    : base;
}

/** The branches **Remove repository…** retires: those the caller administers through this
 *  token and the page can retire, under the name the first of them is written with, which
 *  is the call's anchor. The server matches the repository's name exactly; a card groups
 *  names case-blind. */
export function retireAllTargets<T extends { repo: string; my_role?: string; unreadable_reason?: string | null }>(
  branches: readonly T[],
  selfService = true,
): T[] {
  // With `self_service` off `code.repos` lists only configured branches, which the server
  // refuses to retire (REPO_FROM_CONFIG). A branch this token does not name is refused too.
  const mine = selfService ? branches.filter((b) => b.my_role === "admin" && !maintainsOutOfScope(b)) : [];
  const anchor = mine[0];
  return anchor ? mine.filter((b) => b.repo === anchor.repo) : [];
}

/** The namespaces a repository's retirement took off the list: those it erases, and those
 *  it retired and could not erase. */
export function retiredBy(out: {
  removed: readonly { namespace: string }[];
  refused: readonly { namespace: string; retired?: boolean }[];
}): string[] {
  return [...out.removed, ...out.refused.filter((r) => r.retired)].map((r) => r.namespace);
}

/** The two steps a repository whose documents are in a collection takes before it can be
 *  removed (`DOCUMENTS_PLACED`): its removal erases its own namespace alone. */
export const DOCUMENTS_PLACED_STEPS =
  "Its documents are in a collection. First turn them off on its Documents panel; remove the repository once the panel no longer says they are leaving.";

/** Whether a removal was refused because the repository's documents are in a collection:
 *  the thrown error's code, or a `refused` entry's. */
export function documentsPlaced(e: unknown): boolean {
  return !!e && typeof e === "object" && (e as { code?: unknown }).code === "DOCUMENTS_PLACED";
}

/** The toast after a repository's retirement: what was retired, then each branch that was not wholly. */
export function retireAllSummary(out: {
  repo: string;
  removed: readonly { namespace: string }[];
  refused: readonly { namespace: string; message: string; retired?: boolean }[];
}): string {
  const n = retiredBy(out).length;
  const done = `Retired ${n} ${n === 1 ? "branch" : "branches"} of ${out.repo}`;
  if (out.refused.length === 0) return `${done} · ${n === 1 ? "its" : "their"} rows are purging in the background`;
  // The server's message says whether a branch was left listed or retired and not erased.
  return `${done} · ${out.refused.map((r) => `${r.namespace}: ${r.message}`).join("; ")}`;
}
