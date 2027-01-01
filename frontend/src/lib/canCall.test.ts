import { afterEach, describe, expect, it, vi } from "vitest";
import { isAuthDisabled, isProxyMode, storedToken, type MyNamespaceEntry, type WhoAmI } from "../api";
import { canCallPage } from "./callReason";
import { OP_MIN_ROLE, RANK, allows, canCall, canCallCodeRepos, isMinRole, type GatedOp } from "./canCall";
import { roleOnNamespace } from "./namespaceRole";
import { type RepoRow, canCallOn } from "./namespaceUpdate";
import { must } from "../test/must";
import { generatedOpsText } from "../test/opNames";

// The dashboard never issues a request the token cannot make; when the role is unknown it
// does not poll.

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  isAuthDisabled: vi.fn(() => false),
  storedToken: vi.fn(() => null),
  isProxyMode: vi.fn(() => false),
}));

const user = (roles: string[]): WhoAmI => ({ authenticated: true, subject: "u@example.com", org: "dev", roles });

describe("canCall, and canCallPage for an op only a page asks about", () => {
  it("a writer reaches proposal decisions: in its own namespace it decides its session memories", () => {
    expect(canCall("memory.proposal_decide", "admin")).toBe(true);
    expect(canCall("memory.proposal_decide", "writer")).toBe(true);
    expect(canCall("memory.proposal_decide", "viewer")).toBe(false);
  });

  // Whatever the token claims: the role read is where a claim becomes a role.
  it("an unknown role never sends a request — the token-only principal's case", () => {
    for (const op of Object.keys(OP_MIN_ROLE) as GatedOp[]) expect(canCall(op, null)).toBe(false);
  });

  it("a known role at or above the registry minimum may call", () => {
    expect(canCall("agents.connected", "viewer")).toBe(true);
    expect(canCall("cost.budget_status", "writer")).toBe(true);
    expect(canCall("memory.health", "admin")).toBe(true);
    expect(canCallPage("conflicts.list", "viewer")).toBe(true);
    expect(canCallPage("audit.list", "admin")).toBe(true);
  });

  it.each([
    "knowledge.source.add",
    "knowledge.source.check",
    "knowledge.source.remove",
    "knowledge.source.sync_now",
  ] as const)("%s admits a writer but refuses a viewer or unknown role", (op) => {
    expect(canCallPage(op, "writer")).toBe(true);
    expect(canCallPage(op, "viewer")).toBe(false);
    expect(canCallPage(op, null)).toBe(false);
  });

  // The role read is the one place a claim becomes a role: neither gate reads a claim.
  it("an admin claim the server admits past its claim, or auth off, opens everything through the role read", () => {
    const star: WhoAmI = { ...user(["ADMIN"]), namespaces: ["*"], reads_org: true };
    const orgAdmin: WhoAmI = { ...user(["org_admin"]), reads_org: true };
    for (const whoami of [star, orgAdmin, { authenticated: false }]) {
      expect(canCallPage("blacklist.remove", roleOnNamespace(whoami, null, "team"))).toBe(true);
      // No namespace picked: no role, and nothing is sent.
      expect(canCallPage("blacklist.remove", roleOnNamespace(whoami, null, ""))).toBe(false);
    }
  });

  it("a flat admin claim over named namespaces goes by its role there, as a writer claim does", () => {
    const named = user(["ADMIN"]);
    expect(canCallPage("conflicts.list", roleOnNamespace(named, null, "team"))).toBe(false);
    expect(canCallPage("conflicts.list", "viewer")).toBe(true);
    expect(canCallPage("blacklist.remove", "viewer")).toBe(false);
    expect(canCallPage("blacklist.remove", "admin")).toBe(true);
  });

  it("with no role read, a `*` admin claim counts on a namespace its token does not name, not on every one", () => {
    // The gate caps a `*` admin claim at the grant held on a namespace the token also names
    // (`authz.claim_cap`): unread, waiting or revoked there, the role is unknown.
    const starNamed: WhoAmI = { ...user(["ADMIN"]), namespaces: ["*", "team"], reads_org: true };
    expect(canCallPage("conflicts.list", roleOnNamespace(starNamed, null, "team"))).toBe(false);
    // A namespace it does not name: the claim stands.
    expect(canCallPage("blacklist.add", roleOnNamespace(starNamed, null, "ops"))).toBe(true);
    // An org admin's own reach is capped by no row.
    const orgAdmin: WhoAmI = { ...user(["ORG_ADMIN"]), namespaces: ["team"], reads_org: true };
    expect(canCallPage("blacklist.remove", roleOnNamespace(orgAdmin, null, "team"))).toBe(true);
  });

  // `none` is a rank of its own, below viewer: the comparison refuses it by rank, not by a
  // key the table lacks. Fails without that rank, or if the role read answers the claim.
  it("sends nothing where the server answered that the token holds no role, which ranks below viewer", () => {
    expect(RANK.none).toBeLessThan(RANK.viewer);
    for (const op of Object.keys(OP_MIN_ROLE) as GatedOp[]) expect(canCall(op, "none")).toBe(false);
    // The role read answers it over an admin claim: the gate refuses a platform admin's
    // token on a restricted namespace it names with no direct grant.
    const platform: WhoAmI = { ...user(["PLATFORM_ADMIN"]), namespaces: ["sealed"], reads_org: true };
    const mine = Object.assign([{ namespace: "sealed", role: "jwt", token_role: null }] as MyNamespaceEntry[], {
      token_roles_read: true,
    });
    expect(canCall("memory.health", roleOnNamespace(platform, mine, "sealed"))).toBe(false);
  });

  it("revision 3: the blacklist ops gate on the role the registry names", () => {
    // Setup's "Never save" panel — the deploy-delta's ten
    // AUTH_INSUFFICIENT from a viewer token with no memory namespace.
    expect(canCallPage("blacklist.list", null)).toBe(false);
    expect(canCallPage("blacklist.list", "viewer")).toBe(true);
    expect(canCallPage("blacklist.add", "viewer")).toBe(false);
    expect(canCallPage("blacklist.add", "writer")).toBe(true);
    expect(canCallPage("blacklist.remove", "writer")).toBe(false);
    expect(canCallPage("blacklist.remove", "admin")).toBe(true);
  });
});

describe("allows: a held role against the role asked", () => {
  it("admits a known role at or above the one asked, and neither no role nor an unknown one", () => {
    expect(allows("viewer", "viewer")).toBe(true);
    expect(allows("writer", "admin")).toBe(true);
    expect(allows("admin", "writer")).toBe(false);
    expect(allows("viewer", "none")).toBe(false);
    expect(allows("viewer", null)).toBe(false);
  });

  // Fails when a source file other than canCall.ts holds the text `>= RANK[`, as a copy of
  // this comparison spelled the same way does: a copy can leave out the unknown role or the
  // role the server answered as none. A comparison spelled any other way passes.
  it("no source file but canCall.ts holds the text `>= RANK[`", () => {
    const sources = import.meta.glob<string>(["../**/*.{ts,tsx}", "!../**/*.test.{ts,tsx}"], {
      query: "?raw",
      import: "default",
      eager: true,
    });
    expect(Object.keys(sources).length).toBeGreaterThan(50);
    const copies = Object.entries(sources)
      .filter(([path, text]) => path !== "./canCall.ts" && />=\s*RANK\[/.test(text))
      .map(([path]) => path);
    expect(copies).toEqual([]);
  });
});

describe("isMinRole: a rank lookup takes a role an op can ask for", () => {
  it("takes viewer, writer and admin, and no other key of the rank table or of an object", () => {
    for (const role of ["viewer", "writer", "admin"]) expect(isMinRole(role)).toBe(true);
    for (const word of ["none", "", "jwt", "ADMIN", "constructor", "toString", "__proto__"])
      expect(isMinRole(word)).toBe(false);
  });
});

describe("canCallOn: an op on one repository row's namespace", () => {
  afterEach(() => {
    vi.mocked(isAuthDisabled).mockReturnValue(false);
    vi.mocked(storedToken).mockReturnValue(null);
    vi.mocked(isProxyMode).mockReturnValue(false);
  });
  const row = (over: Partial<RepoRow> = {}): RepoRow => ({ org: "dev", namespace: "code-x", my_role: "", ...over });
  const token = (roles: string[], namespaces: string[], org = "dev"): WhoAmI => ({
    authenticated: true,
    subject: "u@example.com",
    org,
    namespaces,
    roles,
  });

  it("a standard namespace: an admin claim, or the grant the row states", () => {
    expect(canCallOn("knowledge.source.rotate", row(), token(["ADMIN"], ["*"]))).toBe(true);
    expect(canCallOn("knowledge.source.rotate", row({ my_role: "admin" }), token(["WRITER"], []))).toBe(true);
    expect(canCallOn("knowledge.source.rotate", row({ my_role: "writer" }), token(["WRITER"], []))).toBe(false);
    expect(canCallOn("knowledge.add", row({ my_role: "writer" }), token(["VIEWER"], []))).toBe(true);
    expect(canCallOn("knowledge.delete", row({ my_role: "viewer" }), token(["VIEWER"], ["*"]))).toBe(false);
    expect(canCallOn("knowledge.add", row(), null)).toBe(false);
    expect(canCallOn("knowledge.add", row({ my_role: "writer" }), null)).toBe(true);
  });

  // Fails if a `my_role` that names no role an op asks for counts as a grant: the gate's
  // `none`, list_mine's claim-only `jwt`, a word another build sends, a key every object holds.
  it.each(["none", "jwt", "owner", "constructor"])("a my_role of %s is no grant", (word) => {
    const stated = row({ my_role: word as RepoRow["my_role"] });
    expect(canCallOn("knowledge.inspect", stated, null)).toBe(false);
    expect(canCallOn("knowledge.inspect", stated, token(["VIEWER"], []))).toBe(false);
  });

  it.each([
    "knowledge.source.add",
    "knowledge.source.check",
    "knowledge.source.remove",
    "knowledge.source.sync_now",
  ] as const)("%s reaches a writer grant without opening shared-source administration", (op) => {
    const writer = row({ my_role: "writer" });
    expect(canCallOn(op, writer, token(["WRITER"], []))).toBe(true);
    expect(canCallOn(op, row({ my_role: "viewer" }), token(["VIEWER"], []))).toBe(false);
    expect(canCallOn(op, row(), null)).toBe(false);
    expect(canCallOn("knowledge.source.rotate", writer, token(["WRITER"], []))).toBe(false);
  });

  it("a claim counts only on a token covering the namespace, and a named one is held to its grant", () => {
    expect(canCallOn("knowledge.source.rotate", row(), token(["ADMIN"], ["code-x"]))).toBe(true);
    expect(canCallOn("knowledge.source.rotate", row(), token(["ADMIN"], ["team-x"]))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", row(), token(["ADMIN"], ["*"], "other"))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", row(), token(["ADMIN"], ["*"], "*"))).toBe(true);
    const viewer = row({ my_role: "viewer", my_status: "member" });
    expect(canCallOn("knowledge.source.rotate", viewer, token(["ADMIN"], ["code-x"]))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", viewer, token(["ADMIN"], ["*"]))).toBe(true);
    const pending = row({ my_status: "pending" });
    expect(canCallOn("knowledge.add", pending, token(["WRITER"], ["code-x"]))).toBe(false);
  });

  it("a delegated token: the role its gate admits (`my_role`) alone, whatever its claim", () => {
    const delegated = (namespaces: string[]): WhoAmI => ({ ...token(["ADMIN"], namespaces), delegated: true });
    expect(canCallOn("knowledge.add", row(), delegated(["*"]))).toBe(false);
    expect(canCallOn("knowledge.add", row({ my_role: "viewer" }), delegated(["code-x"]))).toBe(false);
    expect(canCallOn("knowledge.add", row({ my_role: "writer" }), delegated(["code-x"]))).toBe(true);
    expect(canCallOn("knowledge.add", row({ my_role: "viewer" }), token(["ADMIN"], ["*"]))).toBe(true);
  });

  it("platform_admin counts for nothing on a namespace: the member role beside it decides", () => {
    const heldOnly: WhoAmI = { ...token(["PLATFORM_ADMIN"], ["*"]), wielded_roles: ["WRITER"] };
    expect(canCallOn("knowledge.add", row(), token(["PLATFORM_ADMIN"], ["*"]))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", row(), token(["WRITER", "PLATFORM_ADMIN"], ["*"]))).toBe(false);
    expect(canCallOn("knowledge.add", row(), token(["WRITER", "PLATFORM_ADMIN"], ["*"]))).toBe(true);
    expect(canCallOn("knowledge.source.rotate", row(), heldOnly)).toBe(false);
    expect(canCallOn("knowledge.add", row(), heldOnly)).toBe(true);
  });

  it("a restricted namespace: the grant, and a token of its org naming it whose claim reaches", () => {
    const r = (my_role: RepoRow["my_role"]) => row({ classification: "restricted", my_role });
    expect(canCallOn("knowledge.source.rotate", r("admin"), token(["ADMIN"], ["code-x"]))).toBe(true);
    expect(canCallOn("knowledge.source.rotate", r(""), token(["PLATFORM_ADMIN"], ["code-x"]))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", r("admin"), token(["ADMIN"], ["*"]))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", r("admin"), token(["ADMIN"], ["code-x"], "*"))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", r("admin"), token(["WRITER"], ["code-x"]))).toBe(false);
    expect(canCallOn("knowledge.add", r("admin"), token(["WRITER"], ["code-x"]))).toBe(true);
    expect(canCallOn("knowledge.add", r("viewer"), token(["ADMIN"], ["code-x"]))).toBe(false);
    expect(canCallOn("knowledge.add", r("writer"), null)).toBe(false);
  });

  it("auth off with no token: every op, restricted or not", () => {
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    expect(canCallOn("knowledge.source.rotate", row(), null)).toBe(true);
    expect(canCallOn("knowledge.source.rotate", row({ classification: "restricted" }), null)).toBe(true);
  });

  it("auth off with a stored token: the server checks the token, so only the grant counts", () => {
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    vi.mocked(storedToken).mockReturnValue("a.b.c");
    // The auth-off identity is synthesised as a platform admin; it says nothing of the token.
    const local = token(["PLATFORM_ADMIN"], ["local"]);
    expect(canCallOn("knowledge.source.rotate", row(), local)).toBe(false);
    expect(canCallOn("knowledge.source.rotate", row({ my_role: "writer" }), local)).toBe(false);
    expect(canCallOn("knowledge.add", row({ my_role: "writer" }), local)).toBe(true);
    expect(canCallOn("knowledge.source.rotate", row({ my_role: "admin" }), local)).toBe(true);
    expect(canCallOn("knowledge.add", row({ my_role: "admin", classification: "restricted" }), local)).toBe(false);
  });

  it("auth off behind the proxy: its header is a bearer too", () => {
    vi.mocked(isAuthDisabled).mockReturnValue(true);
    vi.mocked(isProxyMode).mockReturnValue(true);
    expect(canCallOn("knowledge.source.rotate", row(), token(["PLATFORM_ADMIN"], ["local"]))).toBe(false);
    expect(canCallOn("knowledge.source.rotate", row({ my_role: "admin" }), null)).toBe(true);
  });
});

describe("canCallCodeRepos", () => {
  const row = (
    namespace: string,
    kind: MyNamespaceEntry["kind"],
    status: "active" | "pending" = "active",
  ): MyNamespaceEntry => ({
    namespace,
    role: "jwt",
    status,
    visibility: "public",
    description: "",
    joined_at: null,
    is_new: false,
    kind,
  });

  it("unknown rows, or none of code kind, send nothing", () => {
    expect(canCallCodeRepos(null, user(["VIEWER"]))).toBe(false);
    expect(canCallCodeRepos([], user(["WRITER"]))).toBe(false);
    expect(canCallCodeRepos([row("team-x", "memory"), row("tracker-clickhouse", "qa")], user(["VIEWER"]))).toBe(false);
    expect(canCallCodeRepos([row("code-clickhouse", "code", "pending")], user(["VIEWER"]))).toBe(false);
  });

  it("an active code-kind row, an admin claim, or auth off reads repositories", () => {
    expect(canCallCodeRepos([row("team-x", "memory"), row("code-clickhouse", "code")], user(["VIEWER"]))).toBe(true);
    expect(canCallCodeRepos(null, user(["ADMIN"]))).toBe(true);
    expect(canCallCodeRepos([], { authenticated: false })).toBe(true);
  });
});

describe("OP_MIN_ROLE mirrors the registry", () => {
  // The boot chunk holds this table. An op only a page asks about goes in callReason.ts's
  // table, which loads with the pages and is pinned in callReason.test.ts: one that lands
  // here fails this case.
  it("holds the ops the shell asks about, and no other", () => {
    expect(Object.keys(OP_MIN_ROLE).sort()).toEqual([
      "agents.connected",
      "cost.budget_status",
      "memory.health",
      "memory.proposal_decide",
    ]);
  });

  // scripts/codegen/sdk_ts_gen.py writes every op's `required_role` into the TS
  // SDK's generated table from the same registry the transport gates on.
  it("every entry matches sdk/typescript/src/generated/ops.ts", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    for (const [op, gate] of Object.entries(OP_MIN_ROLE)) {
      const m = new RegExp(`\\{ name: "${op.replace(".", "\\.")}",[^\\n]*? role: "([a-z_]+)"`).exec(text);
      expect(must(m, `${op} is not in the generated op table`)[1], `${op} minimum role drifted from the registry`).toBe(
        gate.min,
      );
    }
  });
});
