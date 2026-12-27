import { describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import {
  type GatedNamespaceOp,
  PAGE_OP_MIN_ROLE,
  ROLE_LOADING,
  callReason,
  canCallPage,
  codeMember,
  manageLine,
  needsLine,
  roleGap,
} from "./callReason";
import { type GatedOp, OP_MIN_ROLE, canCall } from "./canCall";
import { roleOnNamespace } from "./namespaceRole";
import { generatedOpsText } from "../test/opNames";

const LIMITS = "its own role, and any grant it acts within there, limit it.";

const row = (role: MyNamespaceEntry["role"], status: MyNamespaceEntry["status"] = "active"): MyNamespaceEntry => ({
  namespace: "team",
  role,
  status,
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
});
const token = (roles: string[], namespaces: string[]): WhoAmI => ({
  authenticated: true,
  subject: "u@example.com",
  org: "dev",
  roles,
  namespaces,
});
const SERVER = "The server decides this token's access to team; it does not show here.";
// list_mine's rows with what it says beside them: `true` when the gate answered the token's
// own role on each row it is asked on.
const listed = (rows: MyNamespaceEntry[], token_roles_read: boolean) => Object.assign(rows, { token_roles_read });
// The read a page makes of the caller's role on team, from whoami and list_mine's rows.
const readOf = (who: WhoAmI, rows: MyNamespaceEntry[]) => ({
  role: roleOnNamespace(who, rows, "team"),
  loading: false,
  rows,
});

describe("roleGap", () => {
  it("says why a role is not known yet", () => {
    const who = token(["WRITER"], ["team"]);
    expect(roleGap({ role: null, loading: true, rows: null }, who, "team")).toBe(ROLE_LOADING);
    expect(roleGap({ role: null, loading: false, rows: null }, who, "team")).toBe(
      "Couldn't check your access to team.",
    );
    expect(roleGap({ role: null, loading: false, rows: [row("writer", "pending")] }, who, "team")).toBe(
      "Your request to join team is waiting for an admin.",
    );
    expect(roleGap({ role: null, loading: false, rows: [] }, token(["WRITER"], ["*"]), "team")).toBe(SERVER);
    // A `*` token that also names the namespace and has no row: its claim there is capped.
    expect(roleGap({ role: null, loading: false, rows: [] }, token(["WRITER"], ["*", "team"]), "team")).toBeNull();
    expect(
      callReason("memory.pin", { role: null, loading: false, rows: [] }, token(["WRITER"], ["*", "team"]), "team"),
    ).toBe("Needs writer on team. An admin of it can grant that.");
    // A read list with no row and no `*` claim is no grant: nothing to explain.
    expect(roleGap({ role: null, loading: false, rows: [] }, who, "team")).toBeNull();
  });
});

describe("callReason", () => {
  it("names the role a known role lacks", () => {
    expect(
      callReason("memory.pin", { role: "viewer", loading: false, rows: [row("viewer")] }, token(["USER"], []), "team"),
    ).toBe("Needs writer on team. An admin of it can grant that.");
  });

  it("reads a flat admin claim over named namespaces by its role there, as a writer claim", () => {
    const flat = { ...token(["ADMIN"], ["shared"]), reads_org: false };
    const viewer = { role: "viewer" as const, loading: false, rows: [row("viewer")] };
    // The token does not name team: the viewer grant its subject holds there decides.
    expect(callReason("memory.set", viewer, flat, "team")).toBe("Needs writer on team. An admin of it can grant that.");
    expect(callReason("memory.list", viewer, flat, "team")).toBeNull();
    expect(needsLine("memory.unpin", viewer, flat, "team")).toBe("Needs admin on team. An admin of it can grant that.");
    // No row there once list_mine is read is no grant; an unread list says so.
    expect(callReason("memory.set", { role: null, loading: false, rows: [] }, flat, "team")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
    expect(callReason("memory.set", { role: null, loading: false, rows: null }, flat, "team")).toBe(
      "Couldn't check your access to team.",
    );
    // A `*` admin claim, which the server admits past what the token names, needs no row:
    // the role read says admin with no list.
    const star = { ...token(["ADMIN"], ["*"]), reads_org: true };
    const claimed = { role: roleOnNamespace(star, null, "team"), loading: false, rows: null };
    expect(claimed.role).toBe("admin");
    expect(callReason("memory.unpin", claimed, star, "team")).toBeNull();
  });

  // Fails if a call's reason turns the claim into a role itself: a read that found no role
  // would then be passed over for the claim, on a page whose role is not the claim's to give.
  it("goes by the role read alone, also under an admin claim", () => {
    const star = { ...token(["ADMIN"], ["*"]), reads_org: true };
    const platform = { ...token(["PLATFORM_ADMIN"], []), reads_org: true };
    for (const who of [star, platform]) {
      expect(callReason("memory.list", { role: null, loading: false, rows: null }, who, "team")).toBe(
        "Couldn't check your access to team.",
      );
      expect(callReason("memory.list", { role: null, loading: true, rows: null }, who, "team")).toBe(ROLE_LOADING);
      // The gate's own answer of no role is a known role, said as the role the op needs.
      expect(callReason("memory.list", { role: "none", loading: false, rows: [] }, who, "team")).toBe(
        "Needs viewer on team. An admin of it can grant that.",
      );
      expect(needsLine("memory.unpin", { role: "none", loading: false, rows: [] }, who, "team")).toBe(
        "Needs admin on team. An admin of it can grant that.",
      );
    }
    expect(callReason("memory.list", { role: null, loading: false, rows: [] }, star, "team")).toBe(SERVER);
  });

  it("leaves it to the server for a token scoped per namespace with no direct grant row there", () => {
    const scoped = token([], ["team"]);
    // No row, a claim-only row or an inherited one: no role the client can see.
    expect(callReason("memory.pin", { role: null, loading: false, rows: [] }, scoped, "team")).toBe(SERVER);
    expect(callReason("memory.pin", { role: null, loading: false, rows: [row("jwt")] }, scoped, "team")).toBe(SERVER);
    expect(
      callReason(
        "memory.pin",
        { role: "viewer", loading: false, rows: [{ ...row("viewer"), inherited: true }] },
        scoped,
        "team",
      ),
    ).toBe(SERVER);
    // A direct grant row caps the scoped token's own role (claim_cap, _scoped_role): it is the most.
    expect(callReason("memory.pin", { role: "viewer", loading: false, rows: [row("viewer")] }, scoped, "team")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
    // The same with a flat role: the row is all there is.
    expect(
      callReason("memory.pin", { role: null, loading: false, rows: [] }, token(["USER"], ["team"]), "team"),
    ).toMatch(/^Needs writer/);
  });

  it("tells a scoped or delegated token the role it acts as, limited by its own role and the grant", () => {
    // The person admins team and notes; the token was minted admin on gated, viewer on team.
    const scoped: WhoAmI = { ...token([], ["gated", "team"]), ns_roles: { gated: "admin", team: "viewer" } };
    const rows: MyNamespaceEntry[] = [
      { ...row("jwt"), namespace: "gated", token_role: "admin" },
      { ...row("admin"), token_role: "viewer" },
      { ...row("admin"), namespace: "notes" },
    ];
    const read = (ns: string) => ({ role: roleOnNamespace(scoped, rows, ns), loading: false, rows });
    expect(callReason("memory.pin", read("gated"), scoped, "gated")).toBeNull();
    expect(callReason("memory.pin", read("team"), scoped, "team")).toBe(
      `Needs writer on team. This token acts as viewer there: ${LIMITS}`,
    );
    expect(needsLine("memory.pin", read("team"), scoped, "team")).toBe(
      `Needs writer on team. This token acts as viewer there: ${LIMITS}`,
    );
    // A row without token_role (outside the map, or from a replica that does not answer it).
    expect(callReason("memory.pin", read("notes"), scoped, "notes")).toBe(
      "The server decides this token's access to notes; it does not show here.",
    );
    expect(needsLine("memory.pin", read("notes"), scoped, "notes")).toBeNull();
    expect(manageLine(scoped, true, false, "team", "viewer")).toBe(
      `Needs admin on team. This token acts as viewer there: ${LIMITS}`,
    );
    expect(manageLine(scoped, true, false, "notes", undefined)).toBe(
      "The server decides this token's access to notes; it does not show here.",
    );
    expect(manageLine(scoped, true, true, "acme/app @ main", "writer")).toBe(
      `Needs maintainer on acme/app @ main. This token acts as writer there: ${LIMITS}`,
    );
    // A delegated `*` token's role there is list_mine's token_role, not its flat claim.
    const star: WhoAmI = { ...token(["WRITER"], ["*"]), delegated: true };
    const capped = [{ ...row("viewer"), token_role: "viewer" as const }];
    expect(
      callReason(
        "memory.pin",
        { role: roleOnNamespace(star, capped, "team"), loading: false, rows: capped },
        star,
        "team",
      ),
    ).toBe(`Needs writer on team. This token acts as viewer there: ${LIMITS}`);
    // A delegated token's row outside its claim.
    const delegated: WhoAmI = { ...token(["WRITER"], ["team"]), delegated: true };
    const outside = [{ ...row("admin"), namespace: "notes" }];
    const role = roleOnNamespace(delegated, outside, "notes");
    expect(callReason("memory.pin", { role, loading: false, rows: outside }, delegated, "notes")).toBe(
      "The server decides this token's access to notes; it does not show here.",
    );
  });

  it("offers a `*` claim what its flat role reaches over a lower grant row, as the gate admits it", () => {
    // `authz.claim_cap` caps only a namespace the token names: the gate's claim step admits
    // a `*` writer claim at writer where its subject holds a viewer grant.
    const rows = listed([row("viewer")], true);
    const star = token(["WRITER"], ["*"]);
    expect(callReason("memory.pin", readOf(star, rows), star, "team")).toBeNull();
    expect(needsLine("memory.pin", readOf(star, rows), star, "team")).toBeNull();
    expect(callReason("memory.unpin", readOf(star, rows), star, "team")).toBe(
      "Needs admin on team. An admin of it can grant that.",
    );
    // A flat role below the op, or a token that names the namespace, keeps "Needs".
    const viewer = token(["VIEWER"], ["*"]);
    expect(callReason("memory.pin", readOf(viewer, rows), viewer, "team")).toMatch(/^Needs writer/);
    const named = token(["WRITER"], ["*", "team"]);
    expect(callReason("memory.pin", readOf(named, rows), named, "team")).toMatch(/^Needs writer/);
    // A `platform_admin` the token does not wield counts as `writer`, which the `*` claim carries.
    const held = { ...token(["PLATFORM_ADMIN"], ["*"]), wielded_roles: ["WRITER"] };
    expect(callReason("memory.pin", readOf(held, rows), held, "team")).toBeNull();
    expect(callReason("memory.unpin", readOf(held, rows), held, "team")).toMatch(/^Needs admin/);
  });

  it("offers nothing where the server answered that the token holds no role", () => {
    // A restricted namespace the token names with no direct grant: list_mine answers its
    // claim-only row with no `token_role`, in a list that read the token's roles.
    const flat = { ...token(["ADMIN"], ["team"]), reads_org: false };
    const rows = listed([{ ...row("jwt"), token_role: null }], true);
    const read = readOf(flat, rows);
    expect(read.role).toBe("none");
    expect(roleGap(read, flat, "team")).toBeNull();
    expect(callReason("memory.list", read, flat, "team")).toBe("Needs viewer on team. An admin of it can grant that.");
    expect(callReason("memory.set", read, flat, "team")).toBe("Needs writer on team. An admin of it can grant that.");
    expect(needsLine("memory.unpin", read, flat, "team")).toBe("Needs admin on team. An admin of it can grant that.");
    expect(manageLine(flat, false, false, "team", read.role)).toBe(
      "Needs admin on team. An admin of it can grant that.",
    );
    // A token whose role is its own on each row is told it holds none there.
    const scoped: WhoAmI = { ...token([], ["team"]), ns_roles: { team: "writer" } };
    const none = readOf(scoped, listed([row("admin")], true));
    expect(none.role).toBe("none");
    expect(callReason("memory.list", none, scoped, "team")).toBe(
      `Needs viewer on team. This token holds no role there: ${LIMITS}`,
    );
    expect(manageLine(scoped, true, false, "team", none.role)).toBe(
      `Needs admin on team. This token holds no role there: ${LIMITS}`,
    );
    // The same rows in a list that did not read the token's roles: the server decides.
    const unread = readOf(scoped, listed([row("admin")], false));
    expect(unread.role).toBeNull();
    expect(callReason("memory.list", unread, scoped, "team")).toBe(SERVER);
  });

  it("holds a `*` admin claim to the grant on a namespace its token also names", () => {
    // `authz.claim_cap`: the token names team, where its subject holds a viewer grant.
    const starNamed = { ...token(["ADMIN"], ["*", "team"]), reads_org: true };
    const read = readOf(starNamed, listed([row("viewer")], true));
    expect(read.role).toBe("viewer");
    expect(callReason("memory.list", read, starNamed, "team")).toBeNull();
    expect(callReason("memory.set", read, starNamed, "team")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
    expect(needsLine("memory.unpin", read, starNamed, "team")).toBe(
      "Needs admin on team. An admin of it can grant that.",
    );
    // Its role there is unknown while list_mine is unread; elsewhere the claim needs no row.
    const unread = { role: null, loading: false, rows: null };
    expect(callReason("memory.set", unread, starNamed, "team")).toBe("Couldn't check your access to team.");
    const elsewhere = { role: roleOnNamespace(starNamed, null, "elsewhere"), loading: false, rows: null };
    expect(callReason("memory.unpin", elsewhere, starNamed, "elsewhere")).toBeNull();
  });

  // Fails when the register asks a reader for more than the read needs, or offers a writer
  // the assignment the server keeps for an admin.
  it("lets a viewer read stewardship and tells a writer that assigning needs an admin", () => {
    const who = token(["USER"], []);
    const viewer = { role: "viewer" as const, loading: false, rows: [row("viewer")] };
    const writer = { role: "writer" as const, loading: false, rows: [row("writer")] };
    expect(callReason("stewardship.list", viewer, who, "team")).toBeNull();
    expect(callReason("stewardship.get", viewer, who, "team")).toBeNull();
    // A review is a writer's: a viewer is told so, a writer is not held back.
    expect(callReason("stewardship.review", viewer, who, "team")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
    expect(callReason("stewardship.review", writer, who, "team")).toBeNull();
    expect(callReason("stewardship.assign", writer, who, "team")).toBe(
      "Needs admin on team. An admin of it can grant that.",
    );
    expect(
      callReason("stewardship.assign", { role: "admin", loading: false, rows: [row("admin")] }, who, "team"),
    ).toBeNull();
  });

  // Fails when a viewer is refused the list of what feeds the namespace, or is offered a
  // save or a delete the server keeps for a writer.
  it("lets a viewer read copy rules and tells them a save and a delete need a writer", () => {
    const who = token(["USER"], []);
    const viewer = { role: "viewer" as const, loading: false, rows: [row("viewer")] };
    const writer = { role: "writer" as const, loading: false, rows: [row("writer")] };
    const needs = "Needs writer on team. An admin of it can grant that.";
    expect(callReason("memory.copy_rule.list", viewer, who, "team")).toBeNull();
    expect(callReason("memory.copy_rule.set", viewer, who, "team")).toBe(needs);
    expect(callReason("memory.copy_rule.delete", viewer, who, "team")).toBe(needs);
    expect(callReason("memory.copy_rule.set", writer, who, "team")).toBeNull();
    expect(callReason("memory.copy_rule.delete", writer, who, "team")).toBeNull();
    // A role that is not read yet says so, and offers no write meanwhile.
    expect(callReason("memory.copy_rule.set", { role: null, loading: true, rows: null }, who, "team")).toBe(
      ROLE_LOADING,
    );
  });
});

describe("needsLine", () => {
  it("names the role only when it is known to fall short", () => {
    const viewer = { role: "viewer" as const, loading: false, rows: [row("viewer")] };
    expect(needsLine("knowledge.delete", viewer, token(["USER"], []), "team")).toBe(
      "Needs writer on team. An admin of it can grant that.",
    );
    // A `*` writer claim is never capped by a grant row: its role there is writer.
    const star = token(["WRITER"], ["*"]);
    expect(needsLine("knowledge.delete", readOf(star, [row("viewer")]), star, "team")).toBeNull();
    // Not known yet, or allowed: no line.
    expect(
      needsLine("knowledge.delete", { role: null, loading: true, rows: null }, token(["USER"], []), "team"),
    ).toBeNull();
    expect(
      needsLine(
        "knowledge.delete",
        { role: "writer", loading: false, rows: [row("writer")] },
        token(["USER"], []),
        "team",
      ),
    ).toBeNull();
  });
});

describe("PAGE_OP_MIN_ROLE", () => {
  it("carries every op a view reads when it opens", () => {
    for (const op of [
      "memory.get",
      "memory.bulk_get",
      "memory.history",
      "memory.related",
      "memory.lineage",
      "memory.provenance",
      "memory.search_trace_log",
      "conversation.threads",
      "conversation.list",
      "conversation.set_logging",
      "namespace.get",
      "namespace.taxonomy",
      "knowledge.list",
      "knowledge.catalog",
      "facts.list",
      "run.list",
      "run.get",
      "grants.list",
      "learnings.list",
      "policy.decisions",
      "consolidations.list",
      "conflicts.allowlist_list",
    ]) {
      expect(PAGE_OP_MIN_ROLE, `${op} missing`).toHaveProperty(op);
    }
  });

  // Setup's "Never save" panel and its checklist read in the background, each for a role
  // that reaches its op.
  it("carries the ops Setup's panels read in the background", () => {
    for (const op of ["blacklist.list", "blacklist.add", "blacklist.remove", "memory.list"]) {
      expect(PAGE_OP_MIN_ROLE, `${op} missing`).toHaveProperty(op);
    }
  });

  // Fails when the Served revisions section gates its listing or its Compare button on a
  // role this table does not hold; the registry check below holds each to the server's.
  it("carries the Served revisions section's two reads", () => {
    expect(PAGE_OP_MIN_ROLE["run.revision_runs"]).toBe("viewer");
    expect(PAGE_OP_MIN_ROLE["run.compare_revisions"]).toBe("viewer");
  });

  // Fails when a source's Explain access offers its call to a role below the registry's.
  it("carries Explain access's call at namespace admin", () => {
    expect(PAGE_OP_MIN_ROLE["knowledge.access.explain"]).toBe("admin");
  });

  // Fails when a finding's Confirm in the Links section is offered to a role below the registry's.
  it("carries a finding's Confirm at namespace admin", () => {
    expect(PAGE_OP_MIN_ROLE["knowledge.links.confirm"]).toBe("admin");
  });

  // An op in both maps would have two roles to keep in step, and `callReason` reads this one.
  it("holds no op that canCall.ts's table holds", () => {
    expect(Object.keys(PAGE_OP_MIN_ROLE).filter((op) => op in OP_MIN_ROLE)).toEqual([]);
  });

  // The page ops' roles, mirrored from the registry the transport gates on, as canCall.ts's are.
  it("every entry matches sdk/typescript/src/generated/ops.ts", async () => {
    const text = await generatedOpsText();
    if (text === null) return; // a frontend-only checkout has no SDK tree
    for (const [op, min] of Object.entries(PAGE_OP_MIN_ROLE)) {
      const m = new RegExp(`\\{ name: "${op.replace(".", "\\.")}",[^\\n]*? role: "([a-z_]+)"`).exec(text);
      expect(m?.[1], `${op} minimum role drifted from the registry`).toBe(min);
    }
  });
});

describe("canCallPage", () => {
  // A page's read asks what `canCall` asks, of whichever table holds its op.
  it("answers an op of either table: a known role that reaches the op's minimum", () => {
    for (const op of Object.keys({ ...PAGE_OP_MIN_ROLE, ...OP_MIN_ROLE }) as GatedNamespaceOp[]) {
      expect(canCallPage(op, null), op).toBe(false);
      expect(canCallPage(op, "none"), op).toBe(false);
      expect(canCallPage(op, "admin"), op).toBe(true);
    }
    // An op of canCall.ts's table, which the boot chunk holds, answers as `canCall` does.
    for (const op of Object.keys(OP_MIN_ROLE) as GatedOp[]) {
      for (const role of [null, "none", "viewer", "writer", "admin"] as const) {
        expect(canCallPage(op, role), `${op} at ${role}`).toBe(canCall(op, role));
      }
    }
    expect(canCallPage("memory.proposal_decide", "viewer")).toBe(false);
    expect(canCallPage("memory.proposal_decide", "writer")).toBe(true);
    // The page's own.
    expect(canCallPage("knowledge.gaps.list", "writer")).toBe(false);
    expect(canCallPage("conflicts.list", "viewer")).toBe(true);
  });
});

describe("codeMember", () => {
  it("counts a live grant on a code namespace, never a claim-only or pending row", () => {
    const code = (role: MyNamespaceEntry["role"], status: MyNamespaceEntry["status"] = "active") => ({
      ...row(role, status),
      kind: "code" as const,
    });
    const read = (r: MyNamespaceEntry) => ({ role: null, loading: false, rows: [r] });
    expect(codeMember(read(code("viewer")), "team")).toBe(true);
    expect(codeMember(read(code("jwt")), "team")).toBe(false);
    expect(codeMember(read(code("viewer", "pending")), "team")).toBe(false);
    expect(codeMember(read(row("viewer")), "team")).toBe(false);
  });
});
