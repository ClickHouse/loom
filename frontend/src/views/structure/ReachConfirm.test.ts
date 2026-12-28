/**
 * An org-scope confirm's words above its reach: a memory-facts action says its dry run's
 * consequence, whichever path asks, below any lead the caller gives, and neither is dropped.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { ORG_LAYER, type Reach } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { confirmReach, reachConfirmed } from "./ReachConfirm";

vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const lines = ["Memory facts follow this in 12 namespaces; payments and ops keep their own setting."];
const reach: Reach = { namespaces: 14, copied: { total: 0, names: [] }, hidden: { total: 0, names: [] }, lines };
const consequence = "caused_by is no longer used for memory facts in org acme; facts keep their verb.";
const ORG = { org: "acme", namespace: ORG_LAYER };

afterEach(() => vi.clearAllMocks());

const asked = () => vi.mocked(confirmAction).mock.calls[0][0].message;

describe("confirmReach", () => {
  // Fails if Stop using or an Undo, which ask through reachConfirmed, says less than the Use
  // row action, which asks through confirmReach itself.
  it("leads a memory-facts action with the dry run's consequence on either path", async () => {
    await reachConfirmed(ORG, "caused_by", "stop_using_for_memory_facts", async () => ({ reach, consequence }));
    expect(asked()).toBe(`${consequence}\n${lines[0]}`);
    vi.clearAllMocks();
    await confirmReach("caused_by", { reach, consequence }, "use_for_memory_facts", "org acme");
    expect(asked()).toBe(`${consequence}\n${lines[0]}`);
  });

  // Fails if a caller's lead replaces a memory-facts action's consequence, or the
  // consequence replaces the lead.
  it("keeps the caller's lead above the consequence", async () => {
    await confirmReach("caused_by", { reach, consequence }, "use_for_memory_facts", "org acme", { lead: "Said." });
    expect(asked()).toBe(`Said.\n${consequence}\n${lines[0]}`);
  });

  // Fails if another action's confirm, whose reach lines say what it does, repeats the
  // consequence its dry run also answers.
  it("leads no other action with the consequence", async () => {
    await reachConfirmed(ORG, "blocks", "hide", async () => ({ reach, consequence: "blocks is hidden." }));
    expect(asked()).toBe(lines[0]);
  });
});
