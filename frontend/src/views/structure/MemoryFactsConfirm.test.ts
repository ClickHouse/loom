/**
 * Use for memory facts' confirm: asked once the dry run answered, with its consequence, and
 * titled with the scope as a person reads it, "org acme" at the org scope.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { type InheritedAnswer, ORG_LAYER, type OntologyEntry, setInherited } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { memoryFactsConfirmed } from "./MemoryFactsConfirm";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  setInherited: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const CAUSED_BY = { kind: "relation_verb", name: "caused_by", origin: "seed", sha256: "absent" } as OntologyEntry;

afterEach(() => vi.clearAllMocks());

describe("memoryFactsConfirmed", () => {
  // Fails when the org scope's title names its reserved namespace.
  it.each([
    [{ org: "acme", namespace: "billing" }, "Use caused_by for memory facts in billing?"],
    [{ org: "acme", namespace: ORG_LAYER }, "Use caused_by for memory facts in org acme?"],
  ])("asks with the dry run's consequence in %o", async (scope, title) => {
    const consequence = "caused_by is used for memory facts; 8 stored facts written as causes read as caused_by.";
    vi.mocked(setInherited).mockResolvedValue({ consequence } as InheritedAnswer);
    expect(await memoryFactsConfirmed(scope, CAUSED_BY)).toBe(true);
    expect(setInherited).toHaveBeenCalledWith(scope, CAUSED_BY, "use_for_memory_facts", { dryRun: true });
    expect(confirmAction).toHaveBeenCalledWith({
      title,
      message: consequence,
      confirmLabel: "Use for memory facts",
    });
  });
});
