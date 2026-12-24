// A repository's audience grants on its card: every reader sees the list and who may set it;
// the trunk's admins add and remove groups in one call each; Public is a dry run and its
// confirm, offered by publicGrantAllowed; a restricted repository takes groups only from an
// org admin with a grant of their own and is never public; a configured list is read-only.
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { type CodeRepoSetAudienceResult, type CodeRepoSummary, setCodeRepoAudienceGrants } from "../api";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { PUBLIC_REPO_REASON } from "../lib/role";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ROLE_NAMESPACE, renderAsRoles, roleState, type TestRole } from "../test/renderAsRoles";
import { render, screen, waitFor, within } from "../test/rtl";
import {
  CONFIG_NOTE,
  RESTRICTED_GROUP_REASON,
  RESTRICTED_WHO_SETS,
  RepoAudienceGrants,
  STANDARD_WHO_SETS,
} from "./RepoAudienceGrants";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  setCodeRepoAudienceGrants: vi.fn(),
}));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));

const set = vi.mocked(setCodeRepoAudienceGrants);
const ORG = "dev";
const RESTRICTED = "Restricted content cannot be readable outside the org.";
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

const onSaved = vi.fn();
const view =
  (over: Partial<CodeRepoSummary> = {}) =>
  () => <RepoAudienceGrants trunk={trunk(over)} busy={false} onSaved={onSaved} />;

/** Signs in as `role`, or as an org admin who also holds the trunk's admin grant. */
function signIn(role: TestRole | "org_admin_maintainer") {
  if (role !== "org_admin_maintainer") return useStore.setState(roleState(role));
  const { whoami, myNamespaces } = roleState("org_admin");
  useStore.setState({ whoami, myNamespaces: myNamespaces.map((m) => ({ ...m, role: "admin" as const })) });
}

const publicButton = () => screen.getByRole("button", { name: "Grant readable outside the org…" });

beforeEach(() => {
  vi.clearAllMocks();
  signIn("viewer");
});

describe("RepoAudienceGrants: the list every reader sees", () => {
  it("names each entry with its source, a group by name with its spelling in code, and no controls for a viewer", async () => {
    await renderAsRoles(view(), ["viewer", "writer"], (_role, s) => {
      const list = s.getByRole("list");
      expect(within(list).getByText("group eng")).toBeInTheDocument();
      expect(within(list).getByText("group:eng").tagName).toBe("CODE");
      expect(within(list).getByText("Public: readable outside the org")).toBeInTheDocument();
      expect(within(list).getAllByText("Set here")).toHaveLength(2);
      expect(s.queryByRole("textbox")).toBeNull();
      expect(s.queryByRole("button")).toBeNull();
    });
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
    signIn("platform_admin");
    render(view({ audience_grants_source: "config" })());
    expect(screen.getAllByText("Configuration")).toHaveLength(2);
    expect(screen.getByText(CONFIG_NOTE)).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows nothing for a server that sends no list", () => {
    signIn("admin");
    const { container } = render(view({ audience_grants: undefined })());
    expect(container).toBeEmptyDOMElement();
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
    set.mockResolvedValue(answer({ audience_grants: ["group:eng", "group:ops"] }));
    render(view({ audience_grants: ["group:eng"] })());
    await user.type(screen.getByRole("textbox", { name: "Group" }), "group:ops");
    await user.click(screen.getByRole("button", { name: "Add group" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(set).toHaveBeenCalledTimes(1);
    expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "group:ops"], {});
    expect(toast).toHaveBeenCalledWith("Saved the audience grants", "ok");
    // The answer's list shows until the repositories are read again.
    expect(screen.getByText("group:ops")).toBeInTheDocument();
  });

  it("removes an entry with one call that sends the shorter list", async () => {
    const user = userEvent.setup();
    set.mockResolvedValue(answer({ audience_grants: ["public"] }));
    render(view()());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, ["public"], {}));
    expect(screen.queryByText("group:eng")).toBeNull();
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
    const owned = "code-app's audience grants are set in the deployment configuration (entry app); change them there";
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
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("reports a change an older server ignored as not applied, a failure", async () => {
    const user = userEvent.setup();
    set.mockResolvedValue(answer({ ignored_args: ["audience_grants"] }));
    render(view()());
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Not applied by this server: audience grants. Try again after the upgrade.",
    );
    expect(toast).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });
});

describe("RepoAudienceGrants: Public, a dry run and its confirm", () => {
  it.each(["org_admin", "platform_admin", "org_admin_maintainer"] as const)(
    "%s: the dry run counts what opens, by namespace name, and Confirm sends its hash",
    async (role) => {
      signIn(role);
      const user = userEvent.setup();
      set
        .mockResolvedValueOnce(
          answer({ audience_grants: ["group:eng"], audience_preview: { ...COUNTS, preview_sha256: "a".repeat(64) } }),
        )
        .mockResolvedValueOnce(answer({ audience_grants: ["group:eng", "public"], audience_applied: COUNTS }));
      render(view({ audience_grants: ["group:eng"] })());
      await user.click(publicButton());
      expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "public"], { dryRun: true });
      const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
      expect(within(step).getByRole("heading", { name: "Make this readable outside the org?" })).toBeInTheDocument();
      expect(within(step).getByText("Code chunks: 1,200")).toBeInTheDocument();
      expect(within(step).getByText(`Namespaces: ${ROLE_NAMESPACE} and team-26-x`)).toBeInTheDocument();
      expect(onSaved).not.toHaveBeenCalled();
      await user.click(within(step).getByRole("button", { name: "Confirm" }));
      await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
      expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["group:eng", "public"], {
        previewSha256: "a".repeat(64),
      });
      expect(toast).toHaveBeenCalledWith("Readable outside the org: 1,200 code chunks, 40 files and 7 rows.", "ok");
      expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
    },
  );

  it("keeps the confirm open with the changed line when access changed since the dry run", async () => {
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
      .mockResolvedValueOnce(answer({ audience_preview: { ...COUNTS, rows: 9, preview_sha256: "c".repeat(64) } }));
    render(view({ audience_grants: [] })());
    await user.click(publicButton());
    const step = await screen.findByRole("region", { name: "Make this readable outside the org?" });
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    expect(await within(step).findByText("Access changed since the dry run. Run it again.")).toBeInTheDocument();
    await user.click(within(step).getByRole("button", { name: "Dry run" }));
    expect(await within(step).findByText("Rows written for no one user: 9")).toBeInTheDocument();
    expect(set).toHaveBeenLastCalledWith(ORG, ROLE_NAMESPACE, ["public"], { dryRun: true });
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("shows the server's words when it refuses the dry run", async () => {
    signIn("platform_admin");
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
    await user.click(publicButton());
    expect(await screen.findByRole("alert")).toHaveTextContent("a restricted repository is never served to public");
    expect(screen.queryByRole("region", { name: "Make this readable outside the org?" })).toBeNull();
  });
});

describe("RepoAudienceGrants: a restricted repository", () => {
  it("offers Public to no one, with why", async () => {
    await renderAsRoles(
      view({ classification: "restricted", audience_grants: ["group:eng"] }),
      ["admin"],
      (_role, s) => {
        expect(s.getByRole("button", { name: "Grant readable outside the org…" })).toHaveAccessibleDescription(
          RESTRICTED,
        );
      },
    );
    signIn("org_admin_maintainer");
    render(view({ classification: "restricted", audience_grants: [] })());
    expect(publicButton()).toHaveAttribute("aria-disabled", "true");
    expect(publicButton()).toHaveAccessibleDescription(RESTRICTED);
  });

  it("takes a group from no maintainer without an org admin claim, who still removes one", async () => {
    signIn("admin");
    const user = userEvent.setup();
    set.mockResolvedValue(answer());
    render(view({ classification: "restricted", audience_grants: ["group:eng"] })());
    expect(screen.getByRole("textbox", { name: "Group" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add group" })).toHaveAccessibleDescription(RESTRICTED_GROUP_REASON);
    await user.click(screen.getByRole("button", { name: "Remove group eng" }));
    await waitFor(() => expect(set).toHaveBeenCalledWith(ORG, ROLE_NAMESPACE, [], {}));
  });

  it("shows an org admin without a grant on it no controls, as the gate refuses them", async () => {
    await renderAsRoles(view({ classification: "restricted" }), ["org_admin"], (_role, s) => {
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
