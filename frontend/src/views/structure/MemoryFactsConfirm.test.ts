/**
 * Use for memory facts' confirm: asked once the dry run answered, in a namespace with its
 * consequence, and at the org scope with its consequence above where the change reaches,
 * titled with the count of namespaces, never the org's reserved namespace.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { type InheritedAnswer, ORG_LAYER, type OntologyEntry, type Reach, setInherited } from "../../api/structure";
import { confirmAction } from "../../components/ConfirmDialog";
import { toastError, toastErrorLine } from "../../components/Toast";
import { ApiError } from "../../lib/errors";
import { memoryFactsConfirmed } from "./MemoryFactsConfirm";
import { ReachUnread } from "./ReachConfirm";

vi.mock("../../api/structure", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api/structure")>()),
  setInherited: vi.fn(),
}));
vi.mock("../../components/ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));
vi.mock("../../components/Toast", () => ({ toastError: vi.fn(), toastErrorLine: vi.fn() }));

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

  // Fails if a namespace's dry run that failed short of a refusal says the change may have
  // been saved after "Nothing was saved.", the two sentences run together by a colon, or
  // offers a Retry beside the row's own Use.
  it("says a namespace's failed dry run as a read: nothing was saved", async () => {
    const lost = new TypeError("Failed to fetch");
    vi.mocked(setInherited).mockRejectedValueOnce(lost);
    expect(await memoryFactsConfirmed({ org: "acme", namespace: "billing" }, CAUSED_BY)).toBe(false);
    expect(toastErrorLine).toHaveBeenCalledWith(
      "Could not check what using caused_by changes. Nothing was saved. Lost connection to Loom.",
      lost,
      undefined,
    );
    expect(toastError).not.toHaveBeenCalled();
    expect(confirmAction).not.toHaveBeenCalled();
  });

  // Fails if a namespace's dry run refused as the change would be is said here as a check
  // that failed, rather than thrown for the row to say as the change's own failure.
  it.each([
    ["a refusal", new ApiError({ status: 422, code: "VALIDATION_ERROR", detail: { reason: "alias_taken" } })],
    ["a term changed since it was read", new ApiError({ status: 409, code: "PRECONDITION_FAILED" })],
    ["a server without the op", new ApiError({ status: 404, code: "UNKNOWN_OP" })],
    [
      "an unfinished upgrade",
      new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } }),
    ],
  ])("throws a namespace's dry run met by %s as it came", async (_case, err) => {
    vi.mocked(setInherited).mockRejectedValueOnce(err);
    await expect(memoryFactsConfirmed({ org: "acme", namespace: "billing" }, CAUSED_BY)).rejects.toBe(err);
    expect(toastErrorLine).not.toHaveBeenCalled();
    expect(toastError).not.toHaveBeenCalled();
    expect(confirmAction).not.toHaveBeenCalled();
  });

  // Fails if the org's dry run that failed short of a refusal is said here, in words that
  // are not R19's, rather than thrown for the row to say as every org row action says it.
  it("throws the org's failed dry run as a reach it could not read", async () => {
    const lost = new TypeError("Failed to fetch");
    vi.mocked(setInherited).mockRejectedValueOnce(lost);
    const checked = memoryFactsConfirmed({ org: "acme", namespace: ORG_LAYER }, CAUSED_BY);
    await expect(checked).rejects.toThrow(ReachUnread);
    await expect(checked).rejects.toMatchObject({
      message: "Could not check where caused_by reaches. Nothing was saved.",
      cause: lost,
    });
    expect(toastErrorLine).not.toHaveBeenCalled();
    expect(toastError).not.toHaveBeenCalled();
    expect(confirmAction).not.toHaveBeenCalled();
  });
});
