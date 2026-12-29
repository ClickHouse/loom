/** A collection-wide source's acknowledgement on the source card, and its admin's Renew. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { updateKnowledgeSource } from "../../api/knowledgeSources";
import { confirmAction } from "../../components/ConfirmDialog";
import { MetaList } from "../../components/ui";
import { ApiError } from "../../lib/errors";
import { listTimeTitle } from "../../lib/format";
import type { AccessRule } from "../../lib/knowledgeSources";
import { Acknowledgement } from "./Acknowledgement";

vi.mock("../../api/knowledgeSources", () => ({ updateKnowledgeSource: vi.fn() }));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const AT = "2026-12-01T09:30:00Z";
const HASH = "d".repeat(64);
const WIDE: AccessRule = {
  reader_policy: "collection_wide",
  reason: "",
  reader_count: 12,
  acknowledged_at: AT,
  acknowledgement: "ok",
};

function card(rule: AccessRule, admin: boolean, onRenewed = vi.fn(), declares = false) {
  render(
    <MetaList>
      <Acknowledgement
        org="acme"
        namespace="docs"
        name="handbook"
        rule={rule}
        admin={admin}
        declares={declares}
        onRenewed={onRenewed}
      />
    </MetaList>,
  );
  return onRenewed;
}

const DUE = "2026-12-20T08:00:00Z";
// The update command the card names for the source it shows.
const UPDATE = "loom knowledge source update --namespace docs --name handbook --upstream-rights";
// What a person with the admin role runs to declare it: the dry run, then its hash, for a
// declaration that needs the acknowledgement; `none` alone where it needs none.
const CONFIRM = "then the same command with `--collection-wide-ack <hash>` in place of `--dry-run`";
const NEEDED = `runs \`${UPDATE} <none|per_item> --dry-run\`, ${CONFIRM}`;
const NONE_ALONE = `runs \`${UPDATE} none\`, or \`${UPDATE} per_item --dry-run\` and ${CONFIRM}`;
// A rule that does not say whether the source needs the acknowledgement.
const STEPS = `${NEEDED} (or with neither, where the dry run finds nothing to acknowledge)`;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Acknowledgement", () => {
  // Fails when the card names the acknowledgement otherwise than the Library column, or
  // offers Renew to a caller who administers nothing.
  it("names the readers and date, with Renew for an admin alone", () => {
    card(WIDE, false);
    expect(screen.getByText(`Collection-wide · 12 readers · acknowledged ${listTimeTitle(AT)}`)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
    cleanup();
    card({ ...WIDE, acknowledged_at: null }, false);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
    cleanup();
    card({ ...WIDE, reader_policy: "source_permission_checked" }, true);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
  });

  // Fails when a collection-wide source that takes no acknowledgement (a chat source with
  // no private channel, a kind meant for the whole namespace) offers a Renew the server
  // refuses as having nothing to preview.
  it("shows no row for a collection-wide source that takes none", () => {
    card({ ...WIDE, acknowledged_at: null, reader_count: null, acknowledgement: null }, true);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
  });

  // Fails when a missing declaration names only Edit assignment, which only the source's
  // assigner can save, and not the update command a person with the admin role runs, or
  // names that command without its dry run and hash where the declaration needs the
  // acknowledgement (refused sent alone), or with a dry run that previews nothing for a
  // `none` that needs none.
  it("says a widened acknowledgement is due, and a missing declaration with no Renew", () => {
    card({ ...WIDE, acknowledgement: "ack_due" }, true);
    expect(
      screen.getByText(`Collection-wide · 12 readers · acknowledged ${listTimeTitle(AT)} · renewal due`),
    ).toBeInTheDocument();
    cleanup();
    card({ ...WIDE, acknowledged_at: null, acknowledgement: "declaration_due" }, true);
    expect(
      screen.getByText(
        `Upstream rights not declared: its assigner declares them in Edit assignment, or a person with the admin role ${STEPS}`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
    // Whether the source needs the acknowledgement as it stands decides how `none` is sent.
    for (const [needed, steps] of [
      [true, NEEDED],
      [false, NONE_ALONE],
    ] as const) {
      cleanup();
      const rule: AccessRule = { ...WIDE, acknowledged_at: null, acknowledgement: "declaration_due" };
      card({ ...rule, acknowledgement_needed: needed }, true);
      expect(
        screen.getByText(
          `Upstream rights not declared: its assigner declares them in Edit assignment, or a person with the admin role ${steps}`,
        ),
      ).toBeInTheDocument();
      // The banner a reader sees before its deadline names the same steps.
      cleanup();
      card({ ...rule, acknowledgement_needed: needed, acknowledgement_due_at: DUE }, false, vi.fn(), true);
      expect(
        screen.getByText(
          `Declaration due by ${listTimeTitle(DUE)}: from then it serves nothing until its assigner declares its upstream rights in Edit assignment, or a person with the admin role ${steps}.`,
        ),
      ).toBeInTheDocument();
    }
  });

  // Fails when a due source hides its deadline from a reader, shows a banner with no
  // deadline to tell, or a withheld one serves no banner to a reader or offers a Renew
  // that cannot lift a missing declaration.
  it("names the deadline in a banner every reader sees, before and past it", () => {
    const due: AccessRule = { ...WIDE, acknowledged_at: null, acknowledgement: "ack_due", acknowledgement_due_at: DUE };
    card(due, true);
    expect(screen.getByText(`Not acknowledged · due by ${listTimeTitle(DUE)}`)).toBeInTheDocument();
    cleanup();
    card(due, false);
    expect(
      screen.getByText(
        `Acknowledgement due by ${listTimeTitle(DUE)}: from then it serves nothing until a person with the admin role renews its acknowledgement.`,
      ),
    ).toBeInTheDocument();
    cleanup();
    card({ ...due, acknowledgement: "declaration_due" }, false, vi.fn(), true);
    expect(
      screen.getByText(
        `Declaration due by ${listTimeTitle(DUE)}: from then it serves nothing until its assigner declares its upstream rights in Edit assignment, or a person with the admin role ${STEPS}.`,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        `Upstream rights not declared · due by ${listTimeTitle(DUE)}: its assigner declares them in Edit assignment, or a person with the admin role ${STEPS}`,
      ),
    ).toBeInTheDocument();
    cleanup();
    // A due source with no deadline yet serves on: a reader is told nothing.
    card({ ...due, acknowledgement_due_at: null }, false);
    expect(screen.queryByText("Acknowledgement")).toBeNull();
    cleanup();
    card({ ...WIDE, acknowledged_at: null, acknowledgement: "withheld", acknowledgement_due_at: DUE }, false);
    expect(
      screen.getByText(
        `Withheld since ${listTimeTitle(DUE)}: it serves nothing and syncs nothing new until a person with the admin role renews its acknowledgement.`,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
    cleanup();
    const withheld: AccessRule = { ...WIDE, acknowledgement: "withheld", acknowledgement_due_at: DUE };
    card(withheld, true);
    expect(screen.getByRole("button", { name: "Renew" })).toBeInTheDocument();
    cleanup();
    card({ ...withheld, upstream_rights: null }, true, vi.fn(), true);
    expect(
      screen.getByText(
        /until its assigner declares its upstream rights in Edit assignment, or a person with the admin/,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Renew" })).toBeNull();
  });

  // Fails when a withheld source running a mapped spec, which declares nothing, is sent to
  // a declaration the server ignores or refuses rather than offered Renew.
  it("offers Renew to a withheld source that declares nothing", () => {
    const withheld: AccessRule = {
      ...WIDE,
      acknowledged_at: null,
      acknowledgement: "withheld",
      acknowledgement_due_at: DUE,
    };
    card(withheld, true, vi.fn(), false);
    expect(screen.getByText(/until a person with the admin role renews its acknowledgement/)).toBeInTheDocument();
    expect(screen.queryByText(/Upstream rights not declared/)).toBeNull();
    expect(screen.getByRole("button", { name: "Renew" })).toBeInTheDocument();
  });

  // Fails when a withheld source that declares `none`, whose card no longer needs the
  // acknowledgement its stamp waits for, names Renew as the way out, which then finds
  // nothing to acknowledge; or when the declaration of `none` is named for a source whose
  // card still needs one, or whose rule does not say (an older server would take the
  // declaration whatever the card says, and on this one it ends nothing where the card it
  // could not read names mail or ignored access columns), or for one declaring `per_item`.
  it("names the declaration of none again only for a source that needs no acknowledgement", () => {
    const withheld: AccessRule = {
      ...WIDE,
      acknowledged_at: null,
      acknowledgement: "withheld",
      acknowledgement_due_at: DUE,
      upstream_rights: "none",
      acknowledgement_needed: false,
    };
    card(withheld, false, vi.fn(), true);
    expect(
      screen.getByText(
        `Withheld since ${listTimeTitle(DUE)}: it serves nothing and syncs nothing new until a person with the admin role declares its upstream rights again with \`${UPDATE} none\`.`,
      ),
    ).toBeInTheDocument();
    for (const rule of [
      { ...withheld, acknowledgement_needed: true },
      { ...withheld, acknowledgement_needed: undefined },
      { ...withheld, upstream_rights: "per_item" as const },
    ]) {
      cleanup();
      card(rule, true, vi.fn(), true);
      expect(screen.getByText(/until a person with the admin role renews its acknowledgement\.$/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Renew" })).toBeInTheDocument();
    }
  });

  // Fails when Renew of a stamp nothing needs answers the update's generic refusal of a dry
  // run that previews nothing, rather than saying there is nothing to acknowledge and what
  // ends the stamp; or when that refusal is reworded for a source whose rule does not say.
  it("says Renew finds nothing to acknowledge for a source that needs none", async () => {
    const refusal = new ApiError({
      status: 422,
      code: "BAD_CONFIG",
      message: "dry_run previews a reads_as mapping",
      detail: { reason: "nothing_to_preview" },
    });
    vi.mocked(updateKnowledgeSource).mockRejectedValue(refusal);
    const withheld: AccessRule = {
      ...WIDE,
      acknowledged_at: null,
      acknowledgement: "withheld",
      acknowledgement_due_at: DUE,
      upstream_rights: "none",
      acknowledgement_needed: false,
    };
    card(withheld, true, vi.fn(), true);
    fireEvent.click(screen.getByRole("button", { name: "Renew" }));
    expect(
      await screen.findByText(
        `Nothing to acknowledge: the source needs no acknowledgement now. A person with the admin role ends its deadline by declaring its upstream rights again with \`${UPDATE} none\`.`,
      ),
    ).toBeInTheDocument();
    cleanup();
    card({ ...withheld, acknowledgement_needed: undefined }, true, vi.fn(), true);
    fireEvent.click(screen.getByRole("button", { name: "Renew" }));
    expect(await screen.findByRole("alert")).not.toHaveTextContent(/Nothing to acknowledge/);
  });

  // Fails when a worker source's declaration is not shown with who made it and when, or
  // names someone when the audit row that names them could not be read.
  it("shows a worker source's declaration, who made it and when", () => {
    const declared: AccessRule = { ...WIDE, upstream_rights: "none", upstream_rights_at: AT };
    card({ ...declared, upstream_rights_by: "ana@example.com" }, false, vi.fn(), true);
    expect(
      screen.getByText(`Upstream rights: not restricted per item, declared by ana@example.com ${listTimeTitle(AT)}`),
    ).toBeInTheDocument();
    cleanup();
    card({ ...declared, upstream_rights: "per_item" }, false, vi.fn(), true);
    expect(screen.getByText(`Upstream rights: restricted per item, declared ${listTimeTitle(AT)}`)).toBeInTheDocument();
  });

  // Fails when a source a public grant opens reads as if its count bounded who reads it.
  it("names a public grant in place of the reader count", () => {
    card({ ...WIDE, public_grant: true }, false);
    expect(screen.getByText(`Collection-wide · public grant · acknowledged ${listTimeTitle(AT)}`)).toBeInTheDocument();
  });

  it("renews from a dry run's count and hash, after the confirm", async () => {
    vi.mocked(updateKnowledgeSource).mockImplementation(async (_id, _name, changes) =>
      changes.dry_run ? ({ reader_count: 14, exposure: null, ack_hash: HASH } as never) : ({} as never),
    );
    const onRenewed = card({ ...WIDE, acknowledged_at: null, acknowledgement: "ack_due" }, true);
    expect(screen.getByText("Not acknowledged")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Renew" }));
    await waitFor(() => expect(onRenewed).toHaveBeenCalledTimes(1));
    expect(vi.mocked(updateKnowledgeSource).mock.calls.map((c) => c[2])).toEqual([
      { dry_run: true },
      { collection_wide_ack: HASH },
    ]);
    expect(vi.mocked(confirmAction).mock.calls[0]?.[0].message).toContain("14 readers now");
  });

  it("stores nothing when the admin cancels", async () => {
    vi.mocked(updateKnowledgeSource).mockResolvedValue({ reader_count: 14, exposure: null, ack_hash: HASH } as never);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    const onRenewed = card(WIDE, true);
    fireEvent.click(screen.getByRole("button", { name: "Renew" }));
    await waitFor(() => expect(confirmAction).toHaveBeenCalledTimes(1));
    expect(updateKnowledgeSource).toHaveBeenCalledTimes(1);
    expect(onRenewed).not.toHaveBeenCalled();
  });
});
