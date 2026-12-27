import type { MyNamespaceEntry, WhoAmI } from "../api";
import { hasAdminClaim } from "./role";
import type { HeldRole } from "./namespaceRole";

/**
 * "The dashboard never issues a request the token cannot make; when the
 * role is unknown it does not poll."
 *
 * Every background read the dashboard fires on mount or on a timer goes
 * through `canCall` first. It answers from what the client already holds —
 * the caller's role on the current namespace, which `roleOnNamespace` reads
 * from the whoami claims and list_mine's rows — and never from a probe request.
 *
 * Each entry is a registry op (`server/operations/*.py`, `required_role`).
 * The transport refuses it with AUTH_INSUFFICIENT unless the principal
 * reaches the role AND may access the namespace (a grant, or a token
 * naming it — `server/auth/authz.py::check_authorized`). The role on the
 * namespace is the only client-side fact that covers both; `null` means
 * the client does not know, and an unknown role makes no request.
 *
 * A `/v1/admin/*` handler is not here: its router admits the token's flat
 * claim alone (`server/insights/app/admin_routes.py`), so a page reading
 * one gates on the claim predicate in `lib/role.ts` its router names.
 *
 * `OP_MIN_ROLE` mirrors the registry; `canCall.test.ts` checks every
 * entry against `sdk/typescript/src/generated/ops.ts`, which
 * `scripts/codegen/sdk_ts_gen.py` writes from the same registry.
 */
export type MinRole = "viewer" | "writer" | "admin";

export interface OpGate {
  readonly min: MinRole;
}

// One shared object per gate: the table sits in the index chunk, and a literal per entry
// costs bytes on every page load.
const VIEWER = { min: "viewer" } as const satisfies OpGate;
const WRITER = { min: "writer" } as const satisfies OpGate;
const ADMIN = { min: "admin" } as const satisfies OpGate;

export const OP_MIN_ROLE = {
  // Gated at a call site: Sidebar badge polls, Recent / MemoryInspector conflict chips.
  // This table loads at boot: an op only `callReason` or `needsLine` is asked about goes in
  // callReason.ts's `PAGE_OP_MIN_ROLE`, which loads with the pages.
  "conflicts.list": VIEWER,
  "cost.budget_status": VIEWER,
  "agents.connected": VIEWER,
  "audit.list": VIEWER,
  // Setup's "Never save" panel (`views/admin/Blacklist.tsx::PrivacyFilters`) must
  // not list the blacklist for every visitor — that is one AUTH_INSUFFICIENT per page
  // load from a viewer token with no memory namespace. The blacklist ops are
  // namespace-scoped (`server/memory/api/ops_blacklist.py`: list VIEWER, add and sweep
  // WRITER, remove ADMIN); the panel reads only when the role is known; its add form shows
  // for every role, disabled below writer, and each control says what it needs.
  // Setup's `memory.list` total for the checklist is gated the same way.
  "blacklist.list": VIEWER,
  "blacklist.add": WRITER,
  "blacklist.remove": ADMIN,
  "memory.auto_retirements": VIEWER,
  "memory.list": VIEWER,
  // The sidebar's probe of watched edges; Health's namespace section and the Memories page's
  // Out of date chip read it on open for a role that reaches it.
  "memory.health": VIEWER,
  // A repository card's Docs and Sources facets (`canCallOn`): Add a document and Remove,
  // and the verbs on a document source; the Library's Sources section (`canCall`) and its
  // writes (`needsLine`).
  "knowledge.add": WRITER,
  "knowledge.delete": WRITER,
  "knowledge.source.add": WRITER,
  "knowledge.source.check": WRITER,
  "knowledge.source.rotate": ADMIN,
  "knowledge.source.remove": WRITER,
  "knowledge.source.sync_now": WRITER,
  "knowledge.source.set_rules": ADMIN,
  // The card's Markdown files as documents (`canCallOn`): the switch and its Save.
  "code.repo.set_documents": ADMIN,
  // The card's audience grants (`canCallOn`): Add group, Remove and the public grant.
  "code.repo.set_access": ADMIN,
  // The card's Check documents (`canCallOn`), and the Library's Checks and the Assistant
  // page's documents card (`callReason`).
  "knowledge.inspect": VIEWER,
  // The Library's gaps tile lists other people's questions.
  "knowledge.gaps.list": ADMIN,
  // A writer decides the session memories it wrote in a namespace that is its own; an
  // administrator decides the rest, and acceptance needs a human one.
  "memory.proposal_decide": WRITER,
  // The assistant's draft of a namespace guide opens the guide editor.
  "namespace.guide_set": WRITER,
  // The header bell polls `task.counts` only for a known role.
  "task.counts": VIEWER,
} as const satisfies Record<string, OpGate>;

export type GatedOp = keyof typeof OP_MIN_ROLE;

// `none`: the server answered that the token holds no role there (`HeldRole`), below viewer.
export const RANK: Record<HeldRole, number> = { none: 0, viewer: 1, writer: 2, admin: 3 };

/** Whether `role` is one an op can ask for: `RANK`'s keys but `none`, which no op asks. */
export function isMinRole(role: string): role is MinRole {
  return role === "viewer" || role === "writer" || role === "admin";
}

/**
 * True when the client can show that the current principal is allowed to
 * call `op`: a known `role` on the op's namespace that reaches the op's minimum. The role
 * read is the one place a claim becomes a role: `roleOnNamespace` reads admin for an admin
 * claim that reaches the namespace (or auth off), with list_mine's rows or without. With
 * no role read (`null`: no namespace, list_mine not loaded, failed, or holding no row for
 * the namespace, under no such claim) the caller is "unknown", which never sends a request.
 */
export function canCall(op: GatedOp, role: HeldRole | null): boolean {
  return role !== null && RANK[role] >= RANK[OP_MIN_ROLE[op].min];
}

/**
 * `code.repos` is not a role gate on the current namespace: the transport
 * authorizes it against the deployment's default code namespace and the
 * handler then omits entries the caller cannot read
 * (`server/code/api/models_repos.py::CodeReposInput`). A token with no code
 * namespace at all is refused outright — three silent 403s per page load
 * from the header bell, Setup's token form and Sharing. The honest client-side fact is
 * standing on at least one code-kind namespace: an active `list_mine` row with `kind ===
 * "code"` (the row model exposes it), or an admin claim / auth off. `null` rows are
 * "unknown" and, as everywhere in this file, send nothing.
 */
export function canCallCodeRepos(mine: readonly MyNamespaceEntry[] | null, whoami: WhoAmI | null): boolean {
  if (hasAdminClaim(whoami)) return true;
  if (mine === null) return false;
  return mine.some((m) => m.kind === "code" && (m.status ?? "active") === "active");
}
