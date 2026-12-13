import { afterEach, describe, expect, it, vi } from "vitest";
import { setCodeRepoDocuments } from "../../api";
import { confirmAction } from "../ConfirmDialog";
import { turnOnDocuments } from "./turnOnDocuments";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  setCodeRepoDocuments: vi.fn(async () => ({ enabled: true })),
}));
vi.mock("../ConfirmDialog", () => ({ confirmAction: vi.fn(async () => true) }));

const OFF = { paths: ["docs/**/*.md"], link_template: "https://git.example.com/acme/api/blob/{commit}/{path}" };

describe("turnOnDocuments", () => {
  afterEach(() => vi.clearAllMocks());

  it("asks with the server's words on what turning them on does, keeping the paths and template", async () => {
    const effects = "Turning it on puts acme/api's Markdown in loom_search for everyone who reads acme/api.";
    await turnOnDocuments("acme", "code-acme-api", "acme/api", { ...OFF, enable_effects: effects });
    expect(confirmAction).toHaveBeenCalledWith(expect.objectContaining({ message: effects }));
    expect(setCodeRepoDocuments).toHaveBeenCalledExactlyOnceWith("acme", "code-acme-api", { enabled: true, ...OFF });
  });

  it("says what the next ingest pass does when the server words no effects", async () => {
    await turnOnDocuments("acme", "code-acme-api", "acme/api", OFF);
    expect(confirmAction).toHaveBeenCalledWith(
      expect.objectContaining({
        message: "The next ingest pass of acme/api brings its Markdown files over as documents.",
      }),
    );
  });

  it("turns nothing on when the person cancels", async () => {
    vi.mocked(confirmAction).mockResolvedValueOnce(false);
    expect(await turnOnDocuments("acme", "code-acme-api", "acme/api", OFF)).toBeNull();
    expect(setCodeRepoDocuments).not.toHaveBeenCalled();
  });
});
