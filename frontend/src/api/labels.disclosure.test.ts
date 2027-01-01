// The disclosure calls of the drawer's Publish: the preview sends the bound target alone and
// lets the server fill the items; the confirm sends every item the preview named with its
// hash; a server a release behind is reported as not publishing, never as a preview, and a
// row the server answers as missing as gone.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { post } from "../api";
import { NotAppliedError } from "../lib/notApplied";
import { confirmDisclosure, DISCLOSURE_GONE, previewDisclosure } from "./labels";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  post: vi.fn(),
}));

const ID = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192";
const ITEM = "knowledge:acl-0123456789abcdef01234567/https://docs.example.com/plan#a";
const SHA = "e".repeat(64);
const answered = {
  items: [ITEM],
  item_count: 1,
  target_readers: 3,
  newly_reading: 1,
  readers_over: null,
  preview_sha256: SHA,
};

describe("disclosure calls", () => {
  beforeEach(() => vi.clearAllMocks());

  it("previews with the target alone and confirms with the preview's items and hash", async () => {
    vi.mocked(post).mockResolvedValueOnce({ disclosure_preview: answered });
    const p = await previewDisclosure("dev", ID, "eng");
    expect(post).toHaveBeenLastCalledWith("/v1/memory.update_by_id", {
      org: "dev",
      memory_id: ID,
      disclosure: { target: "eng" },
      dry_run: true,
    });
    expect(p).toEqual(answered);
    vi.mocked(post).mockResolvedValueOnce({ updated: true });
    expect(await confirmDisclosure("dev", ID, "eng", p)).toBe(true);
    expect(post).toHaveBeenLastCalledWith("/v1/memory.update_by_id", {
      org: "dev",
      memory_id: ID,
      disclosure: { target: "eng", disclose_items: [ITEM] },
      preview_sha256: SHA,
    });
  });

  // An older server answers its own dry run and names the field it ignored.
  it("reports a server that ignores the disclosure as not applied", async () => {
    vi.mocked(post).mockResolvedValueOnce({ updated: false, ignored_args: ["disclosure"] });
    await expect(previewDisclosure("dev", ID, "eng")).rejects.toBeInstanceOf(NotAppliedError);
    vi.mocked(post).mockResolvedValueOnce({ dry_run: true });
    await expect(previewDisclosure("dev", ID, "eng")).rejects.toBeInstanceOf(NotAppliedError);
  });

  // Fails when a row that is gone, or no longer read, is reported as a server that does not
  // publish.
  it("reports a missing row as gone", async () => {
    vi.mocked(post).mockResolvedValueOnce({ updated: false, dry_run: true });
    const refused = previewDisclosure("dev", ID, "eng");
    await expect(refused).rejects.toThrow(DISCLOSURE_GONE);
    await expect(refused).rejects.not.toBeInstanceOf(NotAppliedError);
  });
});
