import { afterEach, describe, expect, it, vi } from "vitest";

const post = vi.hoisted(() => vi.fn());
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { NotAppliedError } from "../lib/notApplied";
import { heldNamespacesNotice, setTrackerStore } from "./tracker";

afterEach(() => vi.clearAllMocks());

describe("tracker source removal", () => {
  it("names the namespaces a legal hold kept and how to finish their removal", () => {
    expect(heldNamespacesNotice([])).toBe("");
    expect(heldNamespacesNotice(["eng-tracker-a"])).toBe(
      "1 namespace stays under legal hold: eng-tracker-a. Release the hold, then delete it.",
    );
    expect(heldNamespacesNotice(["eng-tracker-a", "eng-tracker-b"])).toBe(
      "2 namespaces stay under legal hold: eng-tracker-a, eng-tracker-b. Release the holds, then delete them.",
    );
  });
});

describe("switching the store a tracker reads", () => {
  const change = { store: "loom" as const, store_spec: { read_namespaces: ["team"] } };

  it("sends the switch and returns the store the tracker reads", async () => {
    const answer = { name: "kj", contract: { ok: true }, dry_run: true, written: false, store: "loom" };
    post.mockResolvedValueOnce(answer);
    await expect(setTrackerStore("dev", "kj", change, true)).resolves.toEqual(answer);
    expect(post).toHaveBeenCalledWith("/v1/tracker.source.set_mapping", {
      org: "dev",
      name: "kj",
      ...change,
      dry_run: true,
    });
  });

  it("refuses the answer of a server before store switching, which served a mapping change", async () => {
    post.mockResolvedValueOnce({
      name: "kj",
      contract: { ok: true },
      dry_run: false,
      written: true,
      ignored_args: ["store", "store_spec"],
    });
    const refused = setTrackerStore("dev", "kj", change);
    await expect(refused).rejects.toBeInstanceOf(NotAppliedError);
    await expect(refused).rejects.toThrow(
      "Not applied by this server: the store switch. It served the call as a mapping change, which returns a mapped tracker to Loom's views. Set its mapping again, then send the switch once every Loom server runs this release.",
    );
  });

  it("says a dry run an older server checked wrote nothing", async () => {
    post.mockResolvedValueOnce({
      name: "kj",
      contract: { ok: true },
      dry_run: true,
      written: false,
      ignored_args: ["store", "store_spec"],
    });
    await expect(setTrackerStore("dev", "kj", change, true)).rejects.toThrow(
      "Not applied by this server: the store switch. It checked the call as a mapping change and wrote nothing. Send it again once every Loom server runs this release.",
    );
  });
});
