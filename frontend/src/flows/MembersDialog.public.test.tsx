/** Grant readable outside the org… in a collection's Share dialog: shown while the org's public
 *  grants are on, to whoever reads that switch (an org or platform admin), and offered to a
 *  collection admin who is also an org admin and to a platform admin, disabled with who may use
 *  it for an org admin who is not the collection's admin; a dry run counts what the grant
 *  opens, and Confirm sends its hash. A dry run or a confirm, answered or refused, reads the
 *  members again. A grant to the public reads "readable outside the org" wherever it is
 *  listed, and its removal asks what it hides first. */
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import * as guardrails from "../api/guardrails";
import * as sources from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { PUBLIC_COLLECTION_REASON } from "../lib/publicGrantGate";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { roleState, renderAsRoles, type TestRole } from "../test/renderAsRoles";
import { render, screen, waitFor, within } from "../test/rtl";
import { MembersDialog } from "./MembersDialog";
import { publicPreviewLines } from "./PublicGrant";

vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../api/guardrails", () => ({ getOrgPublicGrants: vi.fn() }));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../components/Toast", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../components/Toast")>()),
  toast: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    listGrants: vi.fn(),
    listCollections: vi.fn(),
    createGrant: vi.fn(),
    revokeGrant: vi.fn(),
  };
});

const ORG = "dev";
const PLACE = "col-handbook";
const ACTION = "Grant readable outside the org…";
const TITLE = "Make this readable outside the org?";
const HASH = "d".repeat(64);
const at = "2026-09-17T14:50:28Z";
const grant = (subject: string, role = "viewer") => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "ada",
});
/** A confirm the server refused for its dry run, by `reason`. */
const refused = (reason: string) =>
  new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "run the dry run again", detail: { reason } });
const COUNTS = {
  items_readable: 13,
  items_without_removals: 12,
  rows_readable: 30,
  feeding_sources: [
    { name: "handbook-wiki", kind: "web", sync_status: "ok", last_synced_at: at },
    { name: "policies", kind: "gdrive", sync_status: "", last_synced_at: null },
  ],
  feeding_sources_truncated: false,
  lapsed_withheld: [{ namespace: "col-team", rows: 4, counted: true, by_rule: { everyone: 4 } }],
  lapsed_withheld_truncated: false,
  shadow_rows_withheld: 2,
};

/** The dialog as the page opens it: the collection's admin by the caller's admin grant there. */
const dialog = (onChanged?: () => void) => (
  <MembersDialog
    open
    onOpenChange={() => {}}
    org={ORG}
    namespace={PLACE}
    label="Handbook"
    manage={!!useStore.getState().myNamespaces?.some((m) => m.role === "admin")}
    onChanged={onChanged}
  />
);

/** Signs in as `role`, or as an org admin who is also the collection's admin. */
function signIn(role: TestRole | "admin_org_admin") {
  if (role !== "admin_org_admin") return useStore.setState(roleState(role));
  const { whoami, myNamespaces } = roleState("org_admin");
  useStore.setState({ whoami, myNamespaces: myNamespaces.map((m) => ({ ...m, role: "admin" as const })) });
}

/** The org's public grants as `org.public_grants` answers them. */
function switchReads(enabled: boolean) {
  vi.mocked(guardrails.getOrgPublicGrants).mockResolvedValue({
    enabled,
    reason: "",
    updated_by: "",
    updated_at: null,
    collections: 0,
    repositories: 0,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  invalidateShared();
  signIn("viewer");
  vi.mocked(sources.listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [] });
  switchReads(true);
  vi.mocked(api.listGrants).mockResolvedValue({ rows: [grant("ada", "admin"), grant("carol")] } as never);
  vi.mocked(api.listCollections).mockResolvedValue({
    collections: [{ namespace: "col-team", parent: "", personal: false, role: "viewer", title: "Team notes" }],
    next_cursor: null,
  } as never);
});

describe("Grant readable outside the org… in the Share dialog", () => {
  it("is offered to a collection admin who is an org admin and to a platform admin alone", async () => {
    for (const role of ["admin_org_admin", "platform_admin"] as const) {
      signIn(role);
      const { unmount } = render(dialog());
      expect(await screen.findByRole("button", { name: ACTION })).not.toHaveAttribute("aria-disabled");
      unmount();
    }
    await renderAsRoles(dialog, ["org_admin"], async (_role, s) => {
      const control = await s.findByRole("button", { name: ACTION });
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(PUBLIC_COLLECTION_REASON);
    });
    // Neither reads the org's switch, which takes an org admin, so neither is shown the control.
    await renderAsRoles(dialog, ["viewer", "admin"], async (_role, s) => {
      await s.findByText("carol");
      expect(s.queryByRole("button", { name: ACTION })).toBeNull();
    });
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("is not shown while the org's public grants are off, nor while the switch cannot be read", async () => {
    for (const answer of ["off", "unread"] as const) {
      if (answer === "off") switchReads(false);
      else vi.mocked(guardrails.getOrgPublicGrants).mockRejectedValue(new Error("unavailable"));
      for (const role of ["admin_org_admin", "platform_admin"] as const) {
        signIn(role);
        const { unmount } = render(dialog());
        await waitFor(() => expect(guardrails.getOrgPublicGrants).toHaveBeenCalledWith(ORG, expect.anything()));
        // The switch's answer settles before the dialog is read.
        await vi
          .mocked(guardrails.getOrgPublicGrants)
          .mock.results.at(-1)
          ?.value.catch(() => {});
        await screen.findByText("carol");
        expect(screen.queryByRole("button", { name: ACTION })).toBeNull();
        unmount();
      }
    }
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("says public grants are off for public typed into the add field while they are, and sends nothing", async () => {
    switchReads(false);
    signIn("admin_org_admin");
    const user = userEvent.setup();
    render(dialog());
    await user.click(await screen.findByRole("button", { name: "Add member" }));
    await user.type(screen.getByRole("textbox", { name: /to share with/ }), "public{Enter}");
    expect(
      await screen.findByText("Public grants are off for this org. An org admin turns them on in Guardrails."),
    ).toBeInTheDocument();
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("says the switch was not read, never that it is off, for public typed while its read failed", async () => {
    vi.mocked(guardrails.getOrgPublicGrants).mockRejectedValue(new Error("unavailable"));
    signIn("admin_org_admin");
    const user = userEvent.setup();
    render(dialog());
    await waitFor(() => expect(guardrails.getOrgPublicGrants).toHaveBeenCalled());
    await vi
      .mocked(guardrails.getOrgPublicGrants)
      .mock.results.at(-1)
      ?.value.catch(() => {});
    await user.click(await screen.findByRole("button", { name: "Add member" }));
    await user.type(screen.getByRole("textbox", { name: /to share with/ }), "public{Enter}");
    expect(
      await screen.findByText("Whether public grants are on for this org could not be read. Try again."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Public grants are off/)).toBeNull();
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("tells a collection admin who reads no switch who may grant readable outside the org", async () => {
    signIn("admin");
    const user = userEvent.setup();
    render(dialog());
    await user.click(await screen.findByRole("button", { name: "Add member" }));
    await user.type(screen.getByRole("textbox", { name: /to share with/ }), "public{Enter}");
    expect(await screen.findByText(PUBLIC_COLLECTION_REASON)).toBeInTheDocument();
    expect(guardrails.getOrgPublicGrants).not.toHaveBeenCalled();
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("is unavailable while only the first grants were read, as a grant to the public may be past them", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    let page = 0;
    vi.mocked(api.listGrants).mockImplementation(
      async () => ({ rows: [grant(`member-${page++}`)], next_cursor: "more" }) as never,
    );
    render(dialog());
    const control = await screen.findByRole("button", { name: ACTION });
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(control).toHaveAccessibleDescription(
      "Only the first 10,000 grants were read, so it may be readable outside the org already.",
    );
    await user.click(control);
    expect(api.createGrant).not.toHaveBeenCalled();
  });

  it("counts what the grant opens before Confirm, then grants with the dry run's hash", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    vi.mocked(api.createGrant)
      .mockResolvedValueOnce({
        subject: "public",
        role: "viewer",
        granted: false,
        preview: { ...COUNTS, preview_sha256: HASH },
      })
      .mockResolvedValueOnce({ subject: "public", role: "viewer", granted: true, applied: COUNTS });
    const onChanged = vi.fn();
    render(
      <MembersDialog
        open
        onOpenChange={() => {}}
        org={ORG}
        namespace={PLACE}
        label="Handbook"
        manage
        onChanged={onChanged}
      />,
    );
    await user.click(await screen.findByRole("button", { name: ACTION }));
    expect(api.createGrant).toHaveBeenLastCalledWith({ org: ORG, namespace: PLACE }, "public", "viewer", {
      dryRun: true,
    });
    const step = await screen.findByRole("region", { name: TITLE });
    expect(within(step).getByRole("heading", { name: TITLE })).toBeInTheDocument();
    expect(
      within(step).getByText("12 items with no removal entry become readable outside the org."),
    ).toBeInTheDocument();
    expect(
      within(step).getByText(
        "1 more item you read carries a removal entry, which can withhold it from readers outside the org.",
      ),
    ).toBeInTheDocument();
    expect(within(step).getByText("Sources that write into it: handbook-wiki and policies.")).toBeInTheDocument();
    expect(
      within(step).getByText(
        "About 4 rows in Team notes stay withheld from readers outside the org: 4 written from places shared with everyone in the org.",
      ),
    ).toBeInTheDocument();
    // The members are read again after the dry run, and again after the grant.
    await waitFor(() => expect(api.listGrants).toHaveBeenCalledTimes(2));
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(api.listGrants).toHaveBeenCalledTimes(3));
    expect(onChanged).toHaveBeenCalledTimes(2);
    expect(api.createGrant).toHaveBeenLastCalledWith({ org: ORG, namespace: PLACE }, "public", "viewer", {
      previewSha256: HASH,
    });
    expect(toast).toHaveBeenCalledWith("Readable outside the org: 12 items with no removal entry and 30 rows.", "ok");
    expect(screen.queryByRole("region", { name: TITLE })).toBeNull();
  });

  // A dry run past its expiry is refused with preview_required: a Confirm kept in its place
  // would be refused the same way at every click.
  it.each([
    ["preview_changed", "Access changed since the dry run. Run it again."],
    ["preview_required", "The dry run expired. Run it again."],
  ])("keeps the confirm open after %s, and runs the dry run again", async (reason, said) => {
    signIn("platform_admin");
    const user = userEvent.setup();
    vi.mocked(api.createGrant)
      .mockResolvedValueOnce({ subject: "public", role: "viewer", preview: { ...COUNTS, preview_sha256: HASH } })
      .mockRejectedValueOnce(refused(reason))
      .mockResolvedValueOnce({
        subject: "public",
        role: "viewer",
        preview: { ...COUNTS, items_without_removals: 13, preview_sha256: "e".repeat(64) },
      });
    render(dialog());
    await user.click(await screen.findByRole("button", { name: ACTION }));
    const step = await screen.findByRole("region", { name: TITLE });
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    expect(await within(step).findByText(said)).toBeInTheDocument();
    await user.click(within(step).getByRole("button", { name: "Dry run" }));
    expect(
      await within(step).findByText("13 items with no removal entry become readable outside the org."),
    ).toBeInTheDocument();
    expect(api.createGrant).toHaveBeenLastCalledWith({ org: ORG, namespace: PLACE }, "public", "viewer", {
      dryRun: true,
    });
  });

  it("reads the members again after a refused confirm, and a grant to the public made meanwhile takes the control's place", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    const onChanged = vi.fn();
    let stored = [grant("ada", "admin"), grant("carol")];
    vi.mocked(api.listGrants).mockImplementation(async () => ({ rows: stored }) as never);
    vi.mocked(api.createGrant)
      .mockResolvedValueOnce({ subject: "public", role: "viewer", preview: { ...COUNTS, preview_sha256: HASH } })
      .mockImplementationOnce(async () => {
        // Another admin granted it to the public after this dry run.
        stored = [...stored, grant("public")];
        throw refused("preview_changed");
      });
    render(dialog(onChanged));
    await user.click(await screen.findByRole("button", { name: ACTION }));
    const step = await screen.findByRole("region", { name: TITLE });
    await user.click(within(step).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Public: readable outside the org")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: TITLE })).toBeNull();
    expect(screen.queryByRole("button", { name: ACTION })).toBeNull();
    expect(api.createGrant).toHaveBeenCalledTimes(2);
    // The page's sharing header is read again as the dialog closes.
    expect(onChanged).toHaveBeenCalled();
  });

  // The server answers the dry run with its preview whatever the grants hold, so the read
  // that follows it is what keeps a second grant from being offered.
  it("reads the members again after a dry run, and a grant to the public made before it leaves no Confirm", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    let stored = [grant("ada", "admin"), grant("carol")];
    vi.mocked(api.listGrants).mockImplementation(async () => ({ rows: stored }) as never);
    vi.mocked(api.createGrant).mockImplementationOnce(async () => {
      // Another admin granted it to the public after the dialog read its members.
      stored = [...stored, grant("public")];
      return { subject: "public", role: "viewer", preview: { ...COUNTS, preview_sha256: HASH } };
    });
    render(dialog());
    await user.click(await screen.findByRole("button", { name: ACTION }));
    expect(await screen.findByText("Public: readable outside the org")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("region", { name: TITLE })).toBeNull());
    expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
    expect(screen.queryByRole("button", { name: ACTION })).toBeNull();
    expect(api.createGrant).toHaveBeenCalledTimes(1);
  });

  it("shows the server's words for a restricted collection, opens no confirm and reads the members again", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    vi.mocked(api.createGrant).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "VALIDATION_FAILED",
        message: "a restricted collection is not granted to public",
        detail: { reason: "public_grant_restricted" },
      }),
    );
    render(dialog());
    const control = await screen.findByRole("button", { name: ACTION });
    expect(api.listGrants).toHaveBeenCalledTimes(1);
    await user.click(control);
    const said = await screen.findByText(/a restricted collection is not granted to public/);
    expect(said.closest('[role="alert"]')).not.toBeNull();
    expect(screen.queryByRole("region", { name: TITLE })).toBeNull();
    await waitFor(() => expect(api.listGrants).toHaveBeenCalledTimes(2));
  });

  it("reports a dry run a server a release behind refused as not applied, and opens no confirm", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    vi.mocked(api.createGrant).mockRejectedValue(
      new ApiError({
        status: 422,
        code: "UNKNOWN_ARGUMENT",
        message: "This server does not know `dry_run` on grants.create; nothing was changed.",
        detail: { ignored_args: ["dry_run"] },
      }),
    );
    render(dialog());
    await user.click(await screen.findByRole("button", { name: ACTION }));
    const said = await screen.findByText(
      "Not applied by this server: a grant readable outside the org. Try again after the upgrade.",
    );
    expect(said.closest('[role="alert"]')).not.toBeNull();
    expect(screen.queryByRole("region", { name: TITLE })).toBeNull();
  });

  it("sends nothing for public typed into the add field, and points to its own control", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    render(dialog());
    await user.click(await screen.findByRole("button", { name: "Add member" }));
    await user.type(screen.getByRole("textbox", { name: /to share with/ }), "public{Enter}");
    expect(await screen.findByText(`To make it readable outside the org, use ${ACTION}`)).toBeInTheDocument();
    expect(api.createGrant).not.toHaveBeenCalled();
  });
});

describe("A grant to the public in the members list", () => {
  const OFF_ROW = "Serves nothing while the org's public grants are off.";
  const IF_ON = "Public: readable outside the org while the org's public grants are on";

  beforeEach(() => {
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [grant("ada", "admin"), grant("public")],
    } as never);
  });

  it("reads as readable outside the org, holds viewer alone and offers no second grant", async () => {
    signIn("admin_org_admin");
    render(dialog());
    const row = (await screen.findByText("Public: readable outside the org")).closest("li");
    expect(row).not.toBeNull();
    expect(within(row as HTMLElement).queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("button", { name: ACTION })).toBeNull();
    expect(document.body.textContent?.toLowerCase()).not.toContain("link");
  });

  it("says a stored grant serves nothing while the org's public grants are off, and names it readable outside the org outright only while they are read on", async () => {
    switchReads(false);
    signIn("admin_org_admin");
    const { unmount } = render(dialog());
    const row = (await screen.findByText(IF_ON)).closest("li");
    expect(await within(row as HTMLElement).findByText(OFF_ROW)).toBeInTheDocument();
    expect(screen.queryByText("Public: readable outside the org")).toBeNull();
    unmount();
    // An answer of on, or a read that failed, which says nothing of the server's switch.
    for (const [answer, label, other] of [
      ["on", "Public: readable outside the org", IF_ON],
      ["unread", IF_ON, "Public: readable outside the org"],
    ] as const) {
      if (answer === "on") switchReads(true);
      else vi.mocked(guardrails.getOrgPublicGrants).mockRejectedValue(new Error("unavailable"));
      const { unmount: close } = render(dialog());
      await screen.findByText(label);
      await vi
        .mocked(guardrails.getOrgPublicGrants)
        .mock.results.at(-1)
        ?.value.catch(() => {});
      expect(await screen.findByText(label)).toBeInTheDocument();
      expect(screen.queryByText(other)).toBeNull();
      expect(screen.queryByText(OFF_ROW)).toBeNull();
      close();
    }
  });

  it("names it readable outside the org while the org's public grants are on to a collection admin who reads no switch", async () => {
    signIn("admin");
    render(dialog());
    const row = (await screen.findByText(IF_ON)).closest("li");
    expect(row).not.toBeNull();
    expect(screen.queryByText("Public: readable outside the org")).toBeNull();
    expect(within(row as HTMLElement).queryByText(OFF_ROW)).toBeNull();
    expect(guardrails.getOrgPublicGrants).not.toHaveBeenCalled();
  });

  it("offers no field classes on the public grant, which reads none unmasked", async () => {
    signIn("admin_org_admin");
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [grant("ada", "admin"), grant("carol"), grant("public")],
      defined_field_classes: ["contact"],
    } as never);
    render(dialog());
    expect(await screen.findByRole("button", { name: "Field classes carol reads unmasked" })).toBeInTheDocument();
    const row = screen.getByText("Public: readable outside the org").closest("li") as HTMLElement;
    expect(within(row).queryByRole("button", { name: /Field classes/ })).toBeNull();
  });

  it("offers no Remove the end date on a public grant that ends, which only its own dry run changes", async () => {
    signIn("admin_org_admin");
    const ends = { expires_at: "2099-01-01T00:00:00Z" };
    vi.mocked(api.listGrants).mockResolvedValue({
      rows: [grant("ada", "admin"), { ...grant("carol"), ...ends }, { ...grant("public"), ...ends }],
    } as never);
    render(dialog());
    expect(await screen.findByRole("button", { name: "Remove the end date of carol's access" })).toBeInTheDocument();
    const row = screen.getByText("Public: readable outside the org").closest("li") as HTMLElement;
    expect(within(row).queryByRole("button", { name: /Remove the end date/ })).toBeNull();
  });

  it("asks what its removal hides first, and revokes without a dry run on Confirm", async () => {
    signIn("admin_org_admin");
    const user = userEvent.setup();
    vi.mocked(api.revokeGrant)
      .mockResolvedValueOnce({ revoked: false, dry_run: true, withheld: [], withheld_truncated: false })
      .mockResolvedValueOnce({ revoked: true });
    render(dialog());
    await user.click(await screen.findByRole("button", { name: "Remove Public: readable outside the org" }));
    await waitFor(() => expect(api.revokeGrant).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.revokeGrant).mock.calls).toEqual([
      [{ org: ORG, namespace: PLACE }, "public", { dryRun: true }],
      [{ org: ORG, namespace: PLACE }, "public"],
    ]);
    expect(vi.mocked(confirmAction).mock.calls[0]?.[0]).toMatchObject({
      title: "Stop making Handbook readable outside the org?",
      confirmLabel: "Stop sharing",
    });
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Stopped making Handbook readable outside the org", "ok"));
  });
});

describe("publicPreviewLines", () => {
  it("names a count this dashboard has no words for by its key, and a cut list", () => {
    const lines = publicPreviewLines(
      { ...COUNTS, feeding_sources_truncated: true, lapsed_withheld_truncated: true, docs_opened: 3 } as never,
      (ns) => ns,
    );
    expect(lines).toContain("Sources that write into it: handbook-wiki, policies and more.");
    expect(lines).toContain("More places hold such rows than shown.");
    expect(lines).toContain("docs opened: 3");
    expect(lines).toContain("2 rows written from places the public does not read stay withheld.");
  });

  it("splits a place's withheld rows by the rule each was written under", () => {
    const place = { namespace: "team-notes", rows: 5, counted: false, by_rule: { everyone: 3, org_readable: 2 } };
    // A rule a newer server adds is shown by its key.
    const later = { namespace: "ops", rows: 0, counted: false, by_rule: { everyone: 0, newer_rule: 0 } };
    const named = { namespace: "eng", rows: 2, counted: true, by_rule: { newer_rule: 2 } };
    const lines = publicPreviewLines({ ...COUNTS, lapsed_withheld: [place, later, named] }, (ns) => ns);
    expect(lines).toContain(
      "At least 5 rows in team-notes stay withheld from readers outside the org: 3 written from places shared with everyone in the org and 2 written from code everyone in the org reads.",
    );
    expect(lines).toContain("Some rows in ops stay withheld from readers outside the org.");
    expect(lines).toContain("About 2 rows in eng stay withheld from readers outside the org: 2 by rule newer rule.");
  });

  it("words a count of one in the singular", () => {
    const one = { namespace: "team-notes", rows: 1, counted: true };
    const lines = publicPreviewLines(
      { ...COUNTS, items_readable: 3, items_without_removals: 1, lapsed_withheld: [one], shadow_rows_withheld: 1 },
      (ns) => ns,
    );
    expect(lines).toContain("1 item with no removal entry becomes readable outside the org.");
    expect(lines).toContain(
      "2 more items you read carry a removal entry, which can withhold them from readers outside the org.",
    );
    expect(lines).toContain("About 1 row in team-notes stays withheld from readers outside the org.");
    expect(lines).toContain("1 row written from places the public does not read stays withheld.");
  });
});
