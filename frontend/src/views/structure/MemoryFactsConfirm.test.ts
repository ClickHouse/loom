/**
 * Use for memory facts' confirm: asked once the dry run answered, in a namespace with its
 * consequence, and at the org scope with where the change reaches, titled with the count of
 * namespaces, never the org's reserved namespace.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { type InheritedAnswer, ORG_LAYER, type OntologyEntry, type Reach, setInherited } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { memoryFactsConfirmed } from "./MemoryFactsConfirm";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  setInherited: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const CAUSED_BY = { kind: "relation_verb", name: "caused_by", origin: "seed", sha256: "absent" } as OntologyEntry;
const consequence = "caused_by is used for memory facts; 8 stored facts written as causes read as caused_by.";

afterEach(() => vi.clearAllMocks());

describe("memoryFactsConfirmed", () => {
  it("asks a namespace with the dry run's consequence", async () => {
    const scope = { org: "acme", namespace: "billing" };
    vi.mocked(setInherited).mockResolvedValue({ consequence } as InheritedAnswer);
    expect(await memoryFactsConfirmed(scope, CAUSED_BY)).toBe(true);
    expect(setInherited).toHaveBeenCalledWith(scope, CAUSED_BY, "use_for_memory_facts", { dryRun: true });
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Use caused_by for memory facts in billing?",
      message: consequence,
      confirmLabel: "Use for memory facts",
    });
  });

  // Fails if the org's Use, which reaches every namespace that takes the org's use, asks
  // with the org layer's own consequence rather than the dry run's reach.
  it("asks the org scope with the dry run's reach", async () => {
    const scope = { org: "acme", namespace: ORG_LAYER };
    const lines = ["Memory facts follow this in 12 namespaces; payments and ops keep their own setting."];
    const reach: Reach = { namespaces: 14, copied: { total: 0, names: [] }, hidden: { total: 0, names: [] }, lines };
    vi.mocked(setInherited).mockResolvedValue({ consequence, reach } as InheritedAnswer);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    expect(await memoryFactsConfirmed(scope, CAUSED_BY)).toBe(false);
    expect(setInherited).toHaveBeenCalledWith(scope, CAUSED_BY, "use_for_memory_facts", { dryRun: true });
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Use caused_by for memory facts in 14 namespaces?",
      message: lines[0],
      confirmLabel: "Use for memory facts",
    });
  });
});
