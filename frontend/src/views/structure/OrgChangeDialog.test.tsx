/**
 * Review org change on a copy of an org term: the line shows while the org changed the term
 * after the copy and this browser kept no copy over that version, the comparison lists only
 * the fields that differ, and a viewer may compare and keep but not follow.
 */
import { cleanup, render, screen } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { OntologyEntry } from "../../api/structure";
import { axeViolations } from "../../test/axe";
import { OrgChangeDialog, changedFields, keepCopy, keptKey, orgChangedCopy } from "./OrgChangeDialog";

const scope = { org: "acme", namespace: "billing" };

const copy = (extra: Partial<OntologyEntry> = {}): OntologyEntry =>
  ({
    kind: "entity_type",
    name: "invoice",
    status: "accepted",
    origin: "org",
    copy_of: "org",
    description: "Billing's invoice",
    aliases: ["bill"],
    usage_notes: "",
    updated_at: "2026-01-01T00:00:00Z",
    inherited_updated_at: "2026-02-01T00:00:00Z",
    inherited_sha256: "b".repeat(64),
    inherited: { description: "The org's invoice", aliases: ["bill"], usage_notes: "Amounts in cents." },
    ...extra,
  }) as OntologyEntry;

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("orgChangedCopy", () => {
  // Fails if Keep this copy hides the line for good, so the next org change goes unseen.
  it("shows the line until this browser keeps the copy over the org's version, and again at the next", () => {
    expect(orgChangedCopy(scope, copy())).toBe(true);
    keepCopy(scope, copy());
    expect(localStorage.getItem(keptKey(scope, copy()))).toBe("b".repeat(64));
    expect(orgChangedCopy(scope, copy())).toBe(false);
    expect(orgChangedCopy(scope, copy({ inherited_sha256: "c".repeat(64) }))).toBe(true);
  });

  it.each([
    ["a copy saved after the org's change", { updated_at: "2026-03-01T00:00:00Z" }],
    ["a followed org term", { copy_of: null }],
    ["a copy of a seed relation", { origin: "seed", copy_of: "seed" }],
    ["a copy with no org version served", { inherited_updated_at: null }],
  ] as [string, Partial<OntologyEntry>][])("shows no line on %s", (_row, extra) => {
    expect(orgChangedCopy(scope, copy(extra))).toBe(false);
  });

  it("keys the kept version by org, namespace, kind and name, encoded", () => {
    expect(keptKey({ org: "a/b", namespace: "x y" }, { kind: "entity_type", name: "n" })).toBe(
      "loom_ontology_kept_v1:a%2Fb/x%20y/entity_type/n",
    );
  });
});

describe("OrgChangeDialog", () => {
  function show(followReason: string | null = null) {
    const calls = { follow: vi.fn(), keep: vi.fn(), close: vi.fn() };
    render(
      <OrgChangeDialog
        scope={scope}
        entry={copy()}
        followReason={followReason}
        busy={false}
        onFollow={calls.follow}
        onKeep={calls.keep}
        onClose={calls.close}
      />,
    );
    return calls;
  }

  it("lists only the fields that differ, with Cancel focused first", async () => {
    expect(changedFields(copy()).map((r) => r.field)).toEqual(["description", "usage_notes"]);
    const calls = show();
    const dialog = screen.getByRole("dialog", { name: "Org acme changed invoice" });
    expect(screen.getAllByRole("row").map((r) => r.textContent)).toEqual([
      "FieldThis copyThe org's",
      "descriptionBilling's invoiceThe org's invoice",
      "usage_notesnoneAmounts in cents.",
    ]);
    expect(screen.getByRole("button", { name: "Cancel" })).toHaveFocus();
    await userEvent.click(screen.getByRole("button", { name: "Keep this copy" }));
    await userEvent.click(screen.getByRole("button", { name: "Follow the org" }));
    expect(calls.keep).toHaveBeenCalledTimes(1);
    expect(calls.follow).toHaveBeenCalledTimes(1);
    expect(await axeViolations(dialog)).toEqual([]);
  });

  // Fails if a viewer can follow, which writes, or cannot keep, which writes to this browser alone.
  it("lets a viewer compare and keep, with Follow the org unavailable", async () => {
    const calls = show("Needs admin on billing. An admin of it can grant that.");
    const follow = screen.getByRole("button", { name: "Follow the org" });
    expect(follow).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(follow);
    expect(calls.follow).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Keep this copy" }));
    expect(calls.keep).toHaveBeenCalledTimes(1);
  });
});
