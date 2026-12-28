/**
 * Use for memory facts' confirm: asked once the dry run answered, in a namespace with its
 * consequence, and at the org scope with its consequence above where the change reaches,
 * titled with the count of namespaces, never the org's reserved namespace.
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
  // without the dry run's reach, or without its consequence, the one sentence that names the
  // spellings memory facts start reading as the relation.
  it("asks the org scope with the dry run's consequence above its reach", async () => {
    const scope = { org: "acme", namespace: ORG_LAYER };
    const said = "caused_by is used for memory facts in org acme; facts written as causes read as caused_by.";
    const lines = ["Memory facts follow this in 12 namespaces; payments and ops keep their own setting."];
    const reach: Reach = { namespaces: 14, copied: { total: 0, names: [] }, hidden: { total: 0, names: [] }, lines };
    vi.mocked(setInherited).mockResolvedValue({ consequence: said, reach } as InheritedAnswer);
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    expect(await memoryFactsConfirmed(scope, CAUSED_BY)).toBe(false);
    expect(setInherited).toHaveBeenCalledWith(scope, CAUSED_BY, "use_for_memory_facts", { dryRun: true });
    expect(confirmAction).toHaveBeenCalledWith({
      title: "Use caused_by for memory facts in 14 namespaces?",
      message: `${said}\n${lines[0]}`,
      confirmLabel: "Use for memory facts",
    });
  });

  // Fails if the org's dry run runs with its opener saying nothing, or says "Checking
  // reach…" past the dry run or in a namespace, where no reach is checked.
  it("tells the opener the org's reach is checked while the dry run runs", async () => {
    const said: string[] = [];
    const dryRun = async () => {
      said.push("dry run");
      return { consequence } as InheritedAnswer;
    };
    const confirm = async () => {
      said.push("confirm");
      return true;
    };
    vi.mocked(setInherited).mockImplementationOnce(dryRun).mockImplementationOnce(dryRun);
    vi.mocked(confirmAction).mockImplementationOnce(confirm).mockImplementationOnce(confirm);
    const checking = (on: boolean) => said.push(on ? "checking" : "checked");
    await memoryFactsConfirmed({ org: "acme", namespace: ORG_LAYER }, CAUSED_BY, checking);
    expect(said).toEqual(["checking", "dry run", "checked", "confirm"]);
    said.length = 0;
    await memoryFactsConfirmed({ org: "acme", namespace: "billing" }, CAUSED_BY, checking);
    expect(said).toEqual(["dry run", "confirm"]);
  });
});
