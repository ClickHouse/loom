import { afterEach, describe, expect, it, vi } from "vitest";
import { setCodeRepoDocuments } from "../../api";
import { confirmAction } from "../ConfirmDialog";
import { enableEffects, turnOnDocuments } from "./turnOnDocuments";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  setCodeRepoDocuments: vi.fn(async () => ({ enabled: true })),
}));
vi.mock("../ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const OFF = { paths: ["docs/**/*.md"], link_template: "https://git.example.com/acme/api/blob/{commit}/{path}" };
const EFFECTS = "Turning it on puts acme/api's Markdown in loom_search for everyone who reads acme/api.";

describe("turnOnDocuments", () => {
  afterEach(() => vi.clearAllMocks());

  it("asks with the server's words on what turning them on does, keeping the paths and template", async () => {
    await turnOnDocuments("acme", "code-acme-api", OFF, EFFECTS);
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ message: EFFECTS }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("acme", "code-acme-api", { enabled: true, ...OFF });
  });

  it("turns nothing on when the person cancels", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    expect(await turnOnDocuments("acme", "code-acme-api", OFF, EFFECTS)).toBeNull();
    expect(setCodeRepoDocuments).not.toHaveBeenCalled();
  });
});

describe("enableEffects", () => {
  it("words the turn-on only for a repository whose files have an address, from a server that words it", () => {
    expect(enableEffects({ repo_id: "r-1", enable_effects: EFFECTS })).toBe(EFFECTS);
    expect(enableEffects({ repo_id: "", enable_effects: EFFECTS })).toBe("");
    expect(enableEffects({})).toBe("");
  });
});
