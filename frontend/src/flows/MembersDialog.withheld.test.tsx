/** Stopping sharing with everyone first asks the server what the revoke would withhold: the
 *  rows written from here into places the caller reads, which only people who can still read
 *  here are served afterwards. A failed count still lets the revoke go ahead. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "../test/rtl";
import * as api from "../api";
import * as sources from "../api/knowledgeSources";
import { confirmAction } from "../components/ConfirmDialog";
import { ApiError } from "../lib/errors";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";
import { MembersDialog } from "./MembersDialog";

vi.mock("../api/knowledgeSources", () => ({ listKnowledgeSources: vi.fn() }));
vi.mock("../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => false) }));
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return { ...actual, listGrants: vi.fn(), listCollections: vi.fn(), revokeGrant: vi.fn() };
});

const ORG = "acme";
const PLACE = "col-handbook";
const TEAM = "col-team";
const at = "2026-09-17T14:50:28Z";
const grant = (subject: string, role = "viewer") => ({
  subject,
  role,
  status: "active",
  granted_at: at,
  granted_by: "alice",
});

const dialog = () => <MembersDialog open onOpenChange={() => {}} org={ORG} namespace={PLACE} label="Handbook" manage />;

/** The message Remove's confirm showed for `name`'s row. */
async function removeMessage(name: string): Promise<string> {
  fireEvent.click(await screen.findByRole("button", { name }));
  await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
  return vi.mocked(confirmAction).mock.calls[0]?.[0].message ?? "";
}

beforeEach(() => {
  vi.clearAllMocks();
  invalidateShared();
  useStore.setState({ whoami: { authenticated: true, subject: "alice", org: ORG, roles: [] } });
  vi.mocked(sources.listKnowledgeSources).mockResolvedValue({ enabled: true, sources: [] });
  vi.mocked(api.listGrants).mockResolvedValue({
    rows: [grant("alice", "admin"), grant("carol"), grant("everyone")],
  } as never);
  vi.mocked(api.listCollections).mockResolvedValue({
    collections: [
      { namespace: PLACE, parent: "", personal: false, role: "admin", title: "Handbook" },
      { namespace: TEAM, parent: "", personal: false, role: "viewer", title: "Team notes" },
    ],
    next_cursor: null,
  } as never);
});

describe("MembersDialog and the rows a revoke withholds", () => {
  it("names each place the revoke hides rows in, by title, with its count", async () => {
    vi.mocked(api.revokeGrant).mockResolvedValue({
      revoked: false,
      dry_run: true,
      withheld: [{ namespace: TEAM, rows: 4 }],
      withheld_truncated: false,
    });
    render(dialog());
    const message = await removeMessage(`Stop sharing with everyone in ${ORG}`);
    expect(api.revokeGrant).toHaveBeenCalledWith({ org: ORG, namespace: PLACE }, "everyone", {
      dryRun: true,
    });
    expect(message).toContain(
      "About 4 rows in Team notes were written from Handbook; after this only people who can still read Handbook see them.",
    );
    expect(message).not.toContain("more places");
  });

  it("says when more places hold such rows than were listed", async () => {
    vi.mocked(api.revokeGrant).mockResolvedValue({
      revoked: false,
      dry_run: true,
      withheld: [{ namespace: TEAM, rows: 1 }],
      withheld_truncated: true,
    });
    render(dialog());
    const message = await removeMessage(`Stop sharing with everyone in ${ORG}`);
    expect(message).toContain(
      "About 1 row in Team notes was written from Handbook; after this only people who can still read Handbook see it.",
    );
    expect(message).toContain("The same holds in more places.");
  });

  it("says when a place holds rows no count has reached yet", async () => {
    vi.mocked(api.revokeGrant).mockResolvedValue({
      revoked: false,
      dry_run: true,
      withheld: [
        { namespace: TEAM, rows: 3, counted: false },
        { namespace: "ops-notes", rows: 0, counted: false },
        { namespace: "lab-notes", rows: 1, counted: false },
      ],
      withheld_truncated: false,
    });
    render(dialog());
    const message = await removeMessage(`Stop sharing with everyone in ${ORG}`);
    expect(message).toContain("At least 3 rows in Team notes were written from Handbook;");
    expect(message).toContain("Some rows in ops-notes were written from Handbook;");
    expect(message).toContain(
      "At least 1 row in lab-notes was written from Handbook; after this only people who can still read Handbook see it.",
    );
  });

  it("keeps Stop sharing busy while the count runs, and frees it when the confirm is dismissed", async () => {
    let answer: (reply: Awaited<ReturnType<typeof api.revokeGrant>>) => void = () => {};
    vi.mocked(api.revokeGrant).mockReturnValue(new Promise((resolve) => (answer = resolve)));
    render(dialog());
    const stop = await screen.findByRole("button", { name: `Stop sharing with everyone in ${ORG}` });
    fireEvent.click(stop);
    await waitFor(() => expect(stop).toBeDisabled());
    fireEvent.click(stop);
    answer({ revoked: false, dry_run: true, withheld: [], withheld_truncated: false });
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(stop).not.toBeDisabled());
    expect(api.revokeGrant).toHaveBeenCalledTimes(1);
  });

  it("still offers the revoke when the count failed", async () => {
    vi.mocked(api.revokeGrant).mockRejectedValueOnce(new Error("503"));
    render(dialog());
    const message = await removeMessage(`Stop sharing with everyone in ${ORG}`);
    expect(message).toContain("The rows this hides could not be counted.");
  });

  it("says a server a release behind cannot count them yet, and revokes plainly on Confirm", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(true);
    vi.mocked(api.revokeGrant)
      .mockRejectedValueOnce(
        new ApiError({
          status: 422,
          code: "UNKNOWN_ARGUMENT",
          message: "This server does not know `dry_run` on grants.revoke; nothing was changed.",
          detail: { code: "UNKNOWN_ARGUMENT", ignored_args: ["dry_run"] },
        }),
      )
      .mockResolvedValueOnce({ revoked: true });
    render(dialog());
    const message = await removeMessage(`Stop sharing with everyone in ${ORG}`);
    expect(message).toContain("This server cannot count the rows this hides yet.");
    expect(message).not.toContain("could not be counted");
    expect(message).not.toMatch(/\d+ rows?/);
    await waitFor(() => expect(api.revokeGrant).toHaveBeenCalledTimes(2));
    expect(vi.mocked(api.revokeGrant).mock.calls[1]).toEqual([{ org: ORG, namespace: PLACE }, "everyone"]);
  });

  it("asks for no count when a person is removed", async () => {
    render(dialog());
    const message = await removeMessage("Remove carol");
    expect(api.revokeGrant).not.toHaveBeenCalled();
    expect(message).not.toContain("rows");
  });
});
