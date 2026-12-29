// A repository's audience grants on its card: every reader sees the list and who may set it;
// whoever the op's gate admits on the trunk adds and removes groups in one call each, and a
// save on a list another change moved names what it put back or took away; Public is a dry
// run on the list stored now and its confirm, offered by publicGrantAllowed; a restricted
// repository takes groups only from an org admin with a grant of their own and is never
// public; a configured list is read-only; a server a release behind stores nothing; a refusal
// reads the repositories again; while the org's public grants are off, an org admin sees the
// stored public noted and Public disabled.
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CodeRepoSetAudienceResult,
  type CodeRepoSummary,
  listCollections,
  setCodeRepoAudienceGrants,
} from "../api";
import * as guardrails from "../api/guardrails";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { invalidateShared } from "../lib/sharedReads";
import { PUBLIC_OFF_ROW, PUBLIC_OFF_TYPED, PUBLIC_SWITCH_UNREAD, PUBLIC_TYPED } from "../lib/publicGrantWords";
import { PUBLIC_REPO_REASON } from "../lib/publicGrantGate";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ROLE_NAMESPACE, renderAsRoles, roleState, type TestRole } from "../test/renderAsRoles";
import { cleanup, render, screen, waitFor, within } from "../test/rtl";
import {
  appliedLine,
  CONFIG_NOTE,
  movedLine,
  PUBLIC_ALREADY_LINE,
  PUBLIC_REMOVED_LINE,
  RESTRICTED_GROUP_REASON,
  RESTRICTED_WHO_SETS,
  RepoAudienceGrants,
  STANDARD_WHO_SETS,
} from "./RepoAudienceGrants";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setCodeRepoAudienceGrants: vi.fn(),
  listCollections: vi.fn(),
}));
vi.mock("../api/guardrails", () => ({ getOrgPublicGrants: vi.fn() }));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const set = vi.mocked(setCodeRepoAudienceGrants);
const ORG = "dev";
const RESTRICTED = "Restricted content cannot be readable outside the org.";
const NOT_APPLIED = "Not applied by this server: audience grants. Try again after the upgrade.";
const PUBLIC_ON = "Public: readable outside the org";
const PUBLIC_IF_ON = "Public: readable outside the org while the org's public grants are on";
const COUNTS = { namespaces: [ROLE_NAMESPACE, "team-26-x"], chunks: 1200, files: 40, rows: 7 };

/** The trunk's row for the caller the store holds: a maintainer by their admin grant. */
function trunk(over: Partial<CodeRepoSummary> = {}): CodeRepoSummary {
  const mine = useStore.getState().myNamespaces ?? [];
  const admin = mine.some((m) => m.namespace === ROLE_NAMESPACE && m.role === "admin");
  return {
    org: ORG,
    namespace: ROLE_NAMESPACE,
    repo: "acme/app",
    branch: "main",
    git_head: "abc123",
    clone_head: "abc123",
    fast_tier_lag: 0,
    scip_lag: 0,
    scip_py_lag: 0,
    indexed_at: "",
    last_refresh_at: "",
    counts: {},
    classification: "standard",
    my_status: "member",
    my_role: admin ? "admin" : "viewer",
    primary_namespace: ROLE_NAMESPACE,
    audience_grants: ["group:eng", "public"],
    audience_grants_source: "op",
    ...over,
  };
}

function answer(over: Partial<CodeRepoSetAudienceResult> = {}): CodeRepoSetAudienceResult {
  return {
    org: ORG,
    namespace: ROLE_NAMESPACE,
    audience_grants: [],
    previous_audience_grants: [],
    audience_grants_source: "op",
    ...over,
  };
}

const reread = vi.fn();
const card = (over: Partial<CodeRepoSummary> = {}) => (
  <RepoAudienceGrants trunk={trunk(over)} busy={false} reread={reread} />
);
const view =
  (over: Partial<CodeRepoSummary> = {}) =>
  () =>
    card(over);

/** Signs in as `role`, its token covering the trunk as the gate asks: a claim role's names
 *  every namespace, so its viewer grant there caps nothing. `org_admin_maintainer`: an org
 *  admin who also holds the trunk's admin grant; `admin_claim_maintainer`: a maintainer whose
 *  admin claim names the trunk, as a restricted repository's gate asks of a maintainer. */
function signIn(role: TestRole | "org_admin_maintainer" | "admin_claim_maintainer") {
  if (role === "org_admin" || role === "platform_admin") {
    const { whoami, myNamespaces } = roleState(role);
    return useStore.setState({ whoami: { ...whoami, namespaces: ["*"] }, myNamespaces });
  }
  if (role !== "org_admin_maintainer" && role !== "admin_claim_maintainer") return useStore.setState(roleState(role));
  const { whoami, myNamespaces } = roleState(role === "org_admin_maintainer" ? "org_admin" : "admin");
  useStore.setState({
    whoami: {
      ...whoami,
      namespaces: [ROLE_NAMESPACE],
      ...(role === "admin_claim_maintainer" ? { roles: ["admin"] } : {}),
    },
    myNamespaces: myNamespaces.map((m) => ({ ...m, role: "admin" as const })),
  });
}

const publicButton = () => screen.getByRole("button", { name: "Grant readable outside the org…" });
/** Public once the org's public grants switch is read, for a caller it decides for. */
const publicShown = () => screen.findByRole("button", { name: "Grant readable outside the org…" });

/** The org's public grants as `org.public_grants` answers them. */
function switchReads(enabled: boolean) {
  vi.mocked(guardrails.getOrgPublicGrants).mockResolvedValue({
    enabled,
    reason: "",
    updated_by: "",
    updated_at: null,
    collections: 0,
    repositories: 1,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  signIn("viewer");
  switchReads(true);
});

describe("RepoAudienceGrants: the list every reader sees", () => {
  it("names each entry with its source, a group by name with its spelling in code, and no controls for a viewer", async () => {
    await renderAsRoles(view(), ["viewer", "writer"], (_role, s) => {
      const list = s.getByRole("list");
      expect(within(list).getByText("group eng")).toBeInTheDocument();
      expect(within(list).getByText("group:eng").tagName).toBe("CODE");
      // A viewer reads no switch, so public is named readable outside the org while it is on.
      expect(within(list).getByText(PUBLIC_IF_ON)).toBeInTheDocument();
      expect(within(list).queryByText(PUBLIC_ON)).toBeNull();
      expect(within(list).getAllByText("Set here")).toHaveLength(2);
      expect(s.queryByRole("textbox")).toBeNull();
      expect(s.queryByRole("button")).toBeNull();
    });
  });

  it("names public readable outside the org outright only to a caller who read the org's switch on", async () => {
    signIn("org_admin");
    const { unmount } = render(view()());
    const entry = (await screen.findByText(PUBLIC_ON)).closest("li") as HTMLElement;
    expect(within(entry).queryByText(PUBLIC_OFF_ROW)).toBeNull();
    expect(screen.queryByText(PUBLIC_IF_ON)).toBeNull();
    unmount();
    // A read that failed says nothing of the server's switch.
    vi.mocked(guardrails.getOrgPublicGrants).mockRejectedValue(new Error("unavailable"));
    render(view()());
    await vi
      .mocked(guardrails.getOrgPublicGrants)
      .mock.results.at(-1)
      ?.value.catch(() => {});
    expect(await screen.findByText(PUBLIC_IF_ON)).toBeInTheDocument();
    expect(screen.queryByText(PUBLIC_ON)).toBeNull();
    expect(screen.queryByText(PUBLIC_OFF_ROW)).toBeNull();
  });

  it("says who may set them for the repository's classification, to every role", async () => {
    const roles = ["viewer", "admin", "org_admin", "platform_admin"] as const;
    await renderAsRoles(view(), roles, (_role, s) => {
      expect(s.getByText(STANDARD_WHO_SETS)).toBeInTheDocument();
    });
    await renderAsRoles(view({ classification: "restricted" }), roles, (_role, s) => {
      expect(s.getByText(RESTRICTED_WHO_SETS)).toBeInTheDocument();
    });
  });

  it("reads a configured list as read-only, with the note on where it is set", async () => {
    signIn("org_admin");
    render(view({ audience_grants_source: "config" })());
    expect(screen.getAllByText("Configuration")).toHaveLength(2);
    expect(screen.getByText(CONFIG_NOTE)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers no control to an org admin whose token does not cover the trunk, as the gate refuses them", () => {
    const { whoami, myNamespaces } = roleState("org_admin");
    useStore.setState({ whoami: { ...whoami, namespaces: ["team-other"] }, myNamespaces });
    render(view()());
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  // Fails if the platform admin role counts as a role on the trunk: the operations role
  // reaches no tenant repository at the gate.
  it("offers no control to a platform admin, whose claim reaches no repository", () => {
    signIn("platform_admin");
    render(view()());
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("has no accessibility violations with its controls", async () => {
    signIn("org_admin");
    const { container } = render(view()());
    expect(await axeViolations(container)).toEqual([]);
  });
});

describe("RepoAudienceGrants: a maintainer who is not an org admin", () => {
  beforeEach(() => signIn("admin"));

  it("adds a group in one call that sends the whole list and nothing else", async () => {
    const user = userEvent.setup();
    set.mockResolvedValue(
      answer({ audience_grants: ["group:eng", "group:ops"], previous_audience_grants: ["group:eng"] }),
    );
    render(view({ audience_grants: ["group:eng"] })());
    await user.type(screen.getByRole("textbox", { name: "Group" }), "group:ops");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    await waitFor(() => expect(reread).toHaveBeenCalledTimes(1));
    expect(set).toHaveBeenCalledTimes(1);
    expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "group:ops"], {});
    expect(toast).toHaveBeenCalledWith("Saved the audience grants", "ok");
    // The answer's list shows until the repositories are read again.
    expect(screen.getByText("group:ops")).toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("removes an entry with one call that sends the shorter list", async () => {
    const user = userEvent.setup();
    set.mockResolvedValue(answer({ audience_grants: ["public"], previous_audience_grants: ["group:eng", "public"] }));
    render(view()());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["public"], {}));
    expect(screen.queryByText("group:eng")).toBeNull();
  });

  it("points `public` typed as a group to its own control, and sends nothing", async () => {
    const user = userEvent.setup();
    render(view({ audience_grants: ["group:eng"] })());
    await user.type(screen.getByRole("textbox", { name: "Group" }), " Public ");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    expect(screen.getByRole("alert")).toHaveTextContent(PUBLIC_TYPED);
    expect(set).not.toHaveBeenCalled();
  });

  it("offers Public disabled with who may set it, and sends nothing", async () => {
    const user = userEvent.setup();
    render(view({ audience_grants: ["group:eng"] })());
    expect(publicButton()).toHaveAttribute("aria-disabled", "true");
    expect(publicButton()).toHaveAccessibleDescription(PUBLIC_REPO_REASON);
    await user.click(publicButton());
    expect(set).not.toHaveBeenCalled();
  });

  it("shows the server's words for a list the configuration took over", async () => {
    const user = userEvent.setup();
    const owned =
      "the audience grants of 'code-app' are set in the deployment configuration (entry app); change them there";
    set.mockRejectedValue(
      new ApiError({
        status: 409,
        code: "PRECONDITION_FAILED",
        message: owned,
        detail: { reason: "audience_grants_entry_owned" },
      }),
    );
    render(view()());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(owned);
    expect(reread).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  it("reads the repositories again when the server refuses a public the save would put back", async () => {
    const user = userEvent.setup();
    // Read with public, which another change has since removed: the save sends it back, and
    // the server takes public only from an org admin.
    const refused = "adding public to code-app's audience grants needs an org admin";
    set.mockRejectedValue(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: refused }));
    render(view()());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(refused);
    expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["public"], {});
    expect(reread).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
  });

  it("drops a save's answer once a read lists another list, so a list that returns to the old one reads as served", async () => {
    const user = userEvent.setup();
    set.mockResolvedValue(
      answer({ audience_grants: ["group:eng", "group:x"], previous_audience_grants: ["group:eng"] }),
    );
    const { rerender } = render(card({ audience_grants: ["group:eng"] }));
    await user.type(screen.getByRole("textbox", { name: "Group" }), "group:x");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    await waitFor(() => expect(reread).toHaveBeenCalledTimes(1));
    // A read that still lists the list before the save keeps its answer.
    rerender(card({ audience_grants: ["group:eng"] }));
    expect(screen.getByText("group:x")).toBeInTheDocument();
    rerender(card({ audience_grants: ["group:eng", "group:x"] }));
    // Another maintainer removed group:x: the list is the one before the save again.
    rerender(card({ audience_grants: ["group:eng"] }));
    expect(screen.queryByText("group:x")).toBeNull();
  });

  it("names what a save put back and took away when another change had moved the list", async () => {
    const user = userEvent.setup();
    // Read as group:eng and group:a; another maintainer has since removed group:a and added
    // group:c, and the save replaces the stored list with the one sent.
    set.mockResolvedValue(
      answer({
        audience_grants: ["group:eng", "group:a", "group:b"],
        previous_audience_grants: ["group:eng", "group:c"],
      }),
    );
    render(view({ audience_grants: ["group:eng", "group:a"] })());
    await user.type(screen.getByRole("textbox", { name: "Group" }), "group:b");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Another change had moved the list since it was read: this save restored group:a, and removed group:c.",
    );
    expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "group:a", "group:b"], {});
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("reports a change an older server refused as not applied, a failure", async () => {
    const user = userEvent.setup();
    // A server a release behind has no audience grants: its access call asks for the rest.
    set.mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        detail: {
          errors: [
            { loc: ["classification"], msg: "Field required" },
            { loc: ["join_policy"], msg: "Field required" },
          ],
        },
      }),
    );
    render(view()());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(NOT_APPLIED);
    expect(screen.getByText("group:eng")).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalled();
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("reports an answer that names the list in ignored_args as not applied, a failure", async () => {
    const user = userEvent.setup();
    set.mockResolvedValue(answer({ audience_grants: ["group:eng"], ignored_args: ["audience_grants"] }));
    render(view({ audience_grants: ["group:eng"] })());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(NOT_APPLIED);
    expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, [], {});
    expect(screen.getByText("group:eng")).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalled();
    expect(reread).toHaveBeenCalledTimes(1);
  });
});

describe("movedLine", () => {
  it("is null when nothing had moved, and names the public grant in words", () => {
    expect(movedLine(["group:a"], ["group:a"], ["group:a", "group:b"])).toBeNull();
    expect(movedLine(["group:a"], ["group:a", "public"], [])).toBe(
      "Another change had moved the list since it was read: this save removed the grant readable outside the org.",
    );
  });
});

describe("RepoAudienceGrants: Public, a dry run and its confirm", () => {
  it.each(["org_admin", "org_admin_maintainer"] as const)(
    "%s: the dry run counts what opens, by namespace name, and Confirm sends its hash",
    async (role) => {
      signIn(role);
      const user = userEvent.setup();
      set
        .mockResolvedValueOnce(
          answer({ audience_grants: ["group:eng"], audience_preview: { ...COUNTS, preview_sha256: "a".repeat(64) } }),
        )
        .mockResolvedValueOnce(
          answer({
            audience_grants: ["group:eng", "public"],
            previous_audience_grants: ["group:eng"],
            audience_applied: COUNTS,
          }),
        );
      render(view({ audience_grants: ["group:eng"] })());
      await user.click(await publicShown());
      expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "public"], { dryRun: true });
      const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
      expect(within(step).getByRole("heading", { name: "Make this readable outside the org?" })).toBeInTheDocument();
      expect(within(step).getByText("Code chunks: 1,200")).toBeInTheDocument();
      expect(within(step).getByText(`Namespaces: ${ROLE_NAMESPACE} and team-26-x`)).toBeInTheDocument();
      expect(reread).not.toHaveBeenCalled();
      await user.click(within(step).getByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(reread).toHaveBeenCalledTimes(1));
      expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "public"], {
        previewSha256: "a".repeat(64),
      });
      expect(toast).toHaveBeenCalledWith("Readable outside the org: 1,200 code chunks, 40 files and 7 rows.", "ok");
      expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
      // The list had not moved: the confirm's own public is no entry it put back.
      expect(screen.queryByRole("status")).toBeNull();
    },
  );

  it("names each place whose rows stay withheld from readers outside the org, by its title", async () => {
    signIn("org_admin_maintainer");
    invalidateShared();
    vi.mocked(listCollections).mockResolvedValue({
      collections: [{ namespace: "col-team", parent: "", personal: false, role: "viewer", title: "Team notes" }],
      next_cursor: null,
    } as never);
    const withheld = [{ namespace: "col-team", rows: 4, counted: true, by_rule: { everyone: 4 } }];
    set.mockResolvedValueOnce(
      answer({
        audience_grants: ["group:eng"],
        audience_preview: { ...COUNTS, preview_sha256: "a".repeat(64), withheld, withheld_truncated: true },
      }),
    );
    render(view({ audience_grants: ["group:eng"] })());
    await userEvent.click(await publicShown());
    const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
    expect(
      within(step).getByText(
        "About 4 rows in Team notes stay withheld from readers outside the org: 4 written from places shared with everyone in the org.",
      ),
    ).toBeInTheDocument();
    expect(within(step).getByText("More places hold such rows than shown.")).toBeInTheDocument();
  });

  it("keeps the confirm open with the changed line, and its dry run previews the list stored now", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    const moved = ["group:ops"];
    set
      .mockResolvedValueOnce(answer({ audience_preview: { ...COUNTS, preview_sha256: "b".repeat(64) } }))
      .mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "PRECONDITION_FAILED",
          message: "the repository's access changed since the dry run",
          detail: { reason: "preview_changed" },
        }),
      )
      // Another maintainer added group:ops meanwhile: the dry run answers the list it stores.
      .mockResolvedValueOnce(answer({ audience_grants: moved, audience_preview: { ...COUNTS, preview_sha256: "x" } }))
      .mockResolvedValueOnce(
        answer({ audience_grants: moved, audience_preview: { ...COUNTS, rows: 9, preview_sha256: "c".repeat(64) } }),
      )
      .mockResolvedValueOnce(
        answer({ audience_grants: [...moved, "public"], previous_audience_grants: moved, audience_applied: COUNTS }),
      );
    render(view({ audience_grants: [] })());
    await user.click(await publicShown());
    const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    expect(await within(step).findByText("Access changed since the dry run. Run it again.")).toBeInTheDocument();
    // The refused confirm reads the repositories again, as any refusal does.
    expect(reread).toHaveBeenCalledTimes(1);
    await user.click(within(step).getByRole("button", { name: "Dry run" }));
    expect(await within(step).findByText("Rows written for no one user: 9")).toBeInTheDocument();
    expect(set.mock.calls.slice(2).map(([, , next, opts]) => [next, opts])).toEqual([
      [["public"], { dryRun: true }],
      [["group:ops", "public"], { dryRun: true }],
    ]);
    expect(screen.getByText("group:ops")).toBeInTheDocument();
    expect(reread).toHaveBeenCalledTimes(1);
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(reread).toHaveBeenCalledTimes(2));
    expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["group:ops", "public"], {
      previewSha256: "c".repeat(64),
    });
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("previews adding public to the list stored now, never restoring a group another change removed", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set
      .mockResolvedValueOnce(answer({ audience_grants: [], audience_preview: { ...COUNTS, preview_sha256: "x" } }))
      .mockResolvedValueOnce(answer({ audience_grants: [], audience_preview: { ...COUNTS, preview_sha256: "d" } }))
      .mockResolvedValueOnce(answer({ audience_grants: ["public"], audience_applied: COUNTS }));
    render(view({ audience_grants: ["group:eng"] })());
    await user.click(await publicShown());
    const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
    expect(set.mock.calls.map(([, , next]) => next)).toEqual([["group:eng", "public"], ["public"]]);
    expect(screen.queryByText("group:eng")).toBeNull();
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["public"], { previewSha256: "d" }));
  });

  it("names what a confirm undid when another change made it public meanwhile, as the server then checks no hash", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set
      .mockResolvedValueOnce(
        answer({ audience_grants: ["group:x"], audience_preview: { ...COUNTS, preview_sha256: "e" } }),
      )
      // Another change removed group:x and added group:c and public: the confirm widens
      // nothing, so the server stores the list it sends.
      .mockResolvedValueOnce(
        answer({ audience_grants: ["group:x", "public"], previous_audience_grants: ["group:c", "public"] }),
      );
    render(view({ audience_grants: ["group:x"] })());
    await user.click(await publicShown());
    const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Another change had moved the list since it was read: this save restored group:x, and removed group:c.",
    );
    expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["group:x", "public"], { previewSha256: "e" });
    expect(toast).toHaveBeenCalledWith("Saved the audience grants", "ok");
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("opens no confirm when another change made it readable outside the org already", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set.mockResolvedValueOnce(
      answer({ audience_grants: ["group:eng", "public"], audience_preview: { ...COUNTS, preview_sha256: "x" } }),
    );
    render(view({ audience_grants: ["group:eng"] })());
    await user.click(await publicShown());
    expect(await screen.findByText("Public: readable outside the org")).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(PUBLIC_ALREADY_LINE);
    expect(set).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Grant readable outside the org…" })).toBeNull();
  });

  it("asks to run it again when the list moves under both dry runs", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set
      .mockResolvedValueOnce(
        answer({ audience_grants: ["group:a"], audience_preview: { ...COUNTS, preview_sha256: "x" } }),
      )
      .mockResolvedValueOnce(
        answer({ audience_grants: ["group:b"], audience_preview: { ...COUNTS, preview_sha256: "y" } }),
      );
    render(view({ audience_grants: [] })());
    await user.click(await publicShown());
    expect(await screen.findByRole("alert")).toHaveTextContent("Access changed since the dry run. Run it again.");
    expect(set).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("closes the step and asks once when the list moves under both dry runs after preview_changed", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set
      .mockResolvedValueOnce(answer({ audience_preview: { ...COUNTS, preview_sha256: "b".repeat(64) } }))
      .mockRejectedValueOnce(
        new ApiError({
          status: 409,
          code: "PRECONDITION_FAILED",
          message: "the repository's access changed since the dry run",
          detail: { reason: "preview_changed" },
        }),
      )
      .mockResolvedValueOnce(
        answer({ audience_grants: ["group:a"], audience_preview: { ...COUNTS, preview_sha256: "x" } }),
      )
      .mockResolvedValueOnce(
        answer({ audience_grants: ["group:b"], audience_preview: { ...COUNTS, preview_sha256: "y" } }),
      );
    render(view({ audience_grants: [] })());
    await user.click(await publicShown());
    const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    await user.click(await within(step).findByRole("button", { name: "Dry run" }));
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull(),
    );
    expect(screen.getAllByText("Access changed since the dry run. Run it again.")).toHaveLength(1);
    expect(screen.getByRole("alert")).toHaveTextContent("Access changed since the dry run. Run it again.");
    expect(set).toHaveBeenCalledTimes(4);
    expect(screen.getByText("group:b")).toBeInTheDocument();
    expect(reread).toHaveBeenCalledTimes(2);
    expect(await publicShown()).toBeEnabled();
  });

  it("words the applied counts by number", () => {
    expect(appliedLine({ namespaces: [], chunks: 1, files: 1, rows: 1 })).toBe(
      "Readable outside the org: 1 code chunk, 1 file and 1 row.",
    );
  });

  it("stores nothing when a group save would put back public, which another change removed", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    // Adding public answers its dry run unless a confirm sends the hash: nothing is stored.
    set.mockResolvedValue(
      answer({
        audience_grants: ["group:eng"],
        previous_audience_grants: ["group:eng"],
        audience_preview: { ...COUNTS, preview_sha256: "x" },
      }),
    );
    render(view()());
    await user.type(screen.getByRole("textbox", { name: "Group" }), "group:b");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(PUBLIC_REMOVED_LINE);
    expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "public", "group:b"], {});
    expect(screen.queryByText(/^Public: readable outside the org/)).toBeNull();
    expect(screen.getByRole("button", { name: "Grant readable outside the org…" })).toBeInTheDocument();
    expect(toast).not.toHaveBeenCalled();
    expect(reread).toHaveBeenCalledTimes(1);
  });

  it("reports a dry run an older server refused as not applied", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set.mockRejectedValue(
      new ApiError({
        status: 422,
        code: "UNKNOWN_ARGUMENT",
        message: "This server does not know `dry_run` on code.repo.set_access; nothing was changed.",
        detail: { ignored_args: ["audience_grants", "dry_run"] },
      }),
    );
    render(view({ audience_grants: [] })());
    await user.click(await publicShown());
    expect(await screen.findByRole("alert")).toHaveTextContent(NOT_APPLIED);
    expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
  });

  it("shows the server's words when it refuses the dry run", async () => {
    signIn("org_admin");
    const user = userEvent.setup();
    set.mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "a restricted repository is never served to public",
        detail: { reason: "public_grant_restricted" },
      }),
    );
    render(view({ audience_grants: [] })());
    await user.click(await publicShown());
    expect(await screen.findByRole("alert")).toHaveTextContent("a restricted repository is never served to public");
    expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
  });
});

describe("RepoAudienceGrants: while the org's public grants are off", () => {
  it("notes the stored public as serving nothing and offers Public disabled to an org admin", async () => {
    switchReads(false);
    for (const role of ["org_admin", "platform_admin"] as const) {
      signIn(role);
      const { unmount } = render(view()());
      const entry = screen.getByText(PUBLIC_IF_ON).closest("li") as HTMLElement;
      expect(await within(entry).findByText(PUBLIC_OFF_ROW)).toBeInTheDocument();
      expect(within(entry).getByText(PUBLIC_IF_ON)).toBeInTheDocument();
      unmount();
      render(view({ audience_grants: ["group:eng"] })());
      await waitFor(() => expect(publicButton()).toHaveAttribute("aria-disabled", "true"));
      expect(publicButton()).toHaveAccessibleDescription(PUBLIC_OFF_TYPED);
      cleanup();
    }
    expect(set).not.toHaveBeenCalled();
  });

  it("says public grants are off for public typed as a group, and sends nothing", async () => {
    switchReads(false);
    signIn("org_admin_maintainer");
    const user = userEvent.setup();
    render(view({ audience_grants: ["group:eng"] })());
    await waitFor(() => expect(publicButton()).toHaveAttribute("aria-disabled", "true"));
    await user.type(screen.getByRole("textbox", { name: "Group" }), "public{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent(PUBLIC_OFF_TYPED);
    expect(set).not.toHaveBeenCalled();
  });

  it("reads no switch for a caller who is not an org admin, nor notes one that could not be read", async () => {
    signIn("viewer");
    render(view()());
    expect(guardrails.getOrgPublicGrants).not.toHaveBeenCalled();
    cleanup();
    vi.mocked(guardrails.getOrgPublicGrants).mockRejectedValue(new Error("unavailable"));
    signIn("org_admin");
    render(view()());
    await waitFor(() => expect(guardrails.getOrgPublicGrants).toHaveBeenCalled());
    await vi
      .mocked(guardrails.getOrgPublicGrants)
      .mock.results.at(-1)
      ?.value.catch(() => {});
    expect(screen.queryByText(PUBLIC_OFF_ROW)).toBeNull();
  });
});

describe("RepoAudienceGrants: while the org's public grants switch is read, or its read failed", () => {
  it("offers no Public while the switch is read", async () => {
    vi.mocked(guardrails.getOrgPublicGrants).mockReturnValue(new Promise(() => {}));
    signIn("org_admin_maintainer");
    render(view({ audience_grants: ["group:eng"] })());
    await waitFor(() => expect(guardrails.getOrgPublicGrants).toHaveBeenCalled());
    expect(screen.queryByRole("button", { name: "Grant readable outside the org…" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add group" })).toBeInTheDocument();
  });

  it("offers no Public when the read failed, and says so for public typed as a group", async () => {
    vi.mocked(guardrails.getOrgPublicGrants).mockRejectedValue(new Error("unavailable"));
    signIn("org_admin_maintainer");
    const user = userEvent.setup();
    render(view({ audience_grants: ["group:eng"] })());
    await waitFor(() => expect(guardrails.getOrgPublicGrants).toHaveBeenCalled());
    await user.type(screen.getByRole("textbox", { name: "Group" }), "public{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent(PUBLIC_SWITCH_UNREAD);
    expect(screen.queryByRole("button", { name: "Grant readable outside the org…" })).toBeNull();
    expect(set).not.toHaveBeenCalled();
  });
});

describe("RepoAudienceGrants: a restricted repository", () => {
  it("offers Public to no one, with why", async () => {
    signIn("admin_claim_maintainer");
    const { unmount } = render(view({ classification: "restricted", audience_grants: ["group:eng"] })());
    expect(publicButton()).toHaveAccessibleDescription(RESTRICTED);
    unmount();
    signIn("org_admin_maintainer");
    render(view({ classification: "restricted", audience_grants: [] })());
    expect(publicButton()).toHaveAttribute("aria-disabled", "true");
    expect(publicButton()).toHaveAccessibleDescription(RESTRICTED);
  });

  it("takes a group from no maintainer without an org admin claim, who still removes one", async () => {
    signIn("admin_claim_maintainer");
    const user = userEvent.setup();
    set.mockResolvedValue(answer());
    render(view({ classification: "restricted", audience_grants: ["group:eng"] })());
    expect(screen.getByRole("textbox", { name: "Group" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add group" })).toHaveAccessibleDescription(RESTRICTED_GROUP_REASON);
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, [], {}));
  });

  it("shows an org admin without a grant on it, and a maintainer without an admin claim, no controls", async () => {
    await renderAsRoles(view({ classification: "restricted" }), ["org_admin", "admin"], (_role, s) => {
      expect(s.queryByRole("textbox")).toBeNull();
      expect(s.queryByRole("button")).toBeNull();
    });
  });

  it("takes a group from an org admin holding the trunk's admin grant, alone in its call", async () => {
    signIn("org_admin_maintainer");
    const user = userEvent.setup();
    set.mockResolvedValue(answer({ audience_grants: ["group:h"] }));
    render(view({ classification: "restricted", audience_grants: [] })());
    await user.type(screen.getByRole("textbox", { name: "Group" }), "group:h");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["group:h"], {}));
  });
});
