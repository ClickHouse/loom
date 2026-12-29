/** A failed ingest job's line: its id with Copy for every caller, and Retry with the command
 *  that retries it later for whoever the role read says administers the namespace. */
import { afterEach, describe, expect, it } from "vitest";
import type { MyNamespaceEntry, WhoAmI } from "../api";
import { useStore } from "../lib/state";
import { cleanup, render, screen } from "../test/rtl";
import { FailedJob, retryLine } from "./FailedJob";

const NS = "team";
const JOB = "job-1";

const row = (role: MyNamespaceEntry["role"], over: Partial<MyNamespaceEntry> = {}): MyNamespaceEntry => ({
  namespace: NS,
  role,
  status: "active",
  visibility: "private",
  description: "",
  joined_at: null,
  is_new: false,
  ...over,
});
const person = (roles: string[], over: Partial<WhoAmI> = {}): WhoAmI => ({
  authenticated: true,
  subject: "ann@example.com",
  org: "acme",
  roles,
  ...over,
});

function show(whoami: WhoAmI, mine: MyNamespaceEntry[]) {
  useStore.setState({
    whoami,
    identity: { org: "acme", namespace: NS, agent: "loom-ui" },
    myNamespaces: Object.assign(mine, { token_roles_read: true }),
  });
  render(<FailedJob ingestionId={JOB} namespace={NS} onRetry={() => {}} />);
}

describe("FailedJob", () => {
  afterEach(() => {
    cleanup();
    useStore.setState({ whoami: null, identity: null, myNamespaces: null });
  });

  it("offers Retry and the retry command to an admin of the namespace by grant", () => {
    show(person(["USER"]), [row("admin")]);
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByText(retryLine(JOB, NS, true))).toBeInTheDocument();
  });

  it("hands a writer the id for an admin, with no Retry", () => {
    show(person(["USER"]), [row("writer")]);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.getByText(`An admin of ${NS} can retry it by its id.`)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: `Copy the job id ${JOB}` })).toBeInTheDocument();
  });

  // Fails if an admin claim is read as a role where the gate answered none: the retry
  // administers no access, and the server refuses it on a restricted namespace the token
  // names with no direct grant.
  it("offers no Retry to an org admin's own token the gate answered with no role there", () => {
    show(person(["ORG_ADMIN"], { namespaces: [NS], reads_org: true }), [row("jwt", { token_role: null })]);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.getByText(`An admin of ${NS} can retry it by its id.`)).toBeInTheDocument();
  });

  // Pins the other side: the same token administers a namespace the gate admits its reach on.
  it("offers Retry to an org admin's own token on a namespace its reach covers", () => {
    show(person(["ORG_ADMIN"], { namespaces: [], reads_org: true }), [row("viewer")]);
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});
