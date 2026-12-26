/** The places a change withholds rows in are named by their collection titles, and a title
 *  another place shares carries the place's name, so two places never read the same. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../api";
import { invalidateShared } from "./sharedReads";
import { placeTitles } from "./withheldPlaces";

vi.mock("../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../api")>()),
  listCollections: vi.fn(),
}));

const collection = (namespace: string, title: string) => ({
  namespace,
  parent: "",
  personal: false,
  role: "viewer",
  title,
});

beforeEach(() => {
  vi.clearAllMocks();
  invalidateShared();
  vi.mocked(api.listCollections).mockResolvedValue({
    collections: [
      collection("col-notes", "Notes"),
      collection("col-notes-2", "Notes"),
      collection("col-handbook", "Handbook"),
    ],
    next_cursor: null,
  } as never);
});

describe("placeTitles", () => {
  // Fails when two places with one title read the same, or a unique title gains its name.
  it("names a place by its title, with its name beside a title another collection shares", async () => {
    const title = await placeTitles("acme", ["col-notes", "col-handbook", "team-agent"]);
    expect(title("col-notes")).toBe("Notes (col-notes)");
    expect(title("col-notes-2")).toBe("Notes (col-notes-2)");
    expect(title("col-handbook")).toBe("Handbook");
    expect(title("team-agent")).toBe("team-agent");
  });

  // Fails when a dry run with no place to name reads the collections.
  it("reads no collection when there is no place to name", async () => {
    expect((await placeTitles("acme", []))("col-notes")).toBe("col-notes");
    expect(api.listCollections).not.toHaveBeenCalled();
  });
});
