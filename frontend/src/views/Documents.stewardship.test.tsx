// A document's row menu in the Library opens the stewardship dialog on that document, in
// the place the row lives in.
import { act, cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useStore } from "../lib/state";
import { Documents } from "./Documents";

const ORG = "acme";
const NS = "team";
const URI = "handbook/refunds.md";

/** Every call the page and the dialog make, by op, with its body. */
function stubNetwork() {
  const calls: Array<[string, Record<string, unknown>]> = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      if (init?.body) calls.push([path.replace("/v1/", ""), JSON.parse(String(init.body))]);
      const row = {
        source_uri: URI,
        title: "Refunds",
        original_filename: "refunds.md",
        description: "",
        tags: [],
        chunks: 3,
        bytes: 4096,
        has_blob: true,
        created_at: "2026-09-19T00:00:00Z",
        updated_at: "2026-09-19T00:00:00Z",
        content_type: "text/markdown",
      };
      const body =
        path === "/v1/knowledge.list"
          ? { rows: [row], total: 1, next_cursor: null }
          : path === "/v1/stewardship.get"
            ? { found: false, item: null, reviews: [] }
            : { rows: [], entries: [], sources: [], total: 0, next_cursor: null, status: "ok" };
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

describe("a document's row menu", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    useStore.setState({ identity: null });
  });

  // Fails when the menu has no entry, when the dialog reads a memory under the document's
  // name, or when it reads another namespace than the row's.
  it("opens the stewardship of that document", async () => {
    const calls = stubNetwork();
    act(() => {
      useStore.setState({ identity: { org: ORG, namespace: NS, agent: "loom-ui" }, view: "knowledge" });
    });
    render(<Documents />);
    await userEvent.click(await screen.findByRole("button", { name: "Actions for Refunds" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Stewardship…" }));
    const box = await screen.findByRole("dialog", { name: `Stewardship · ${URI}` });
    expect(box).toHaveTextContent("Who answers for this document, and how often it is reviewed.");
    await waitFor(() => expect(box).toHaveTextContent("No steward is assigned."));
    const read = calls.filter(([op]) => op === "stewardship.get").map(([, body]) => body);
    expect(read).toHaveLength(1);
    expect(read[0]).toMatchObject({ org: ORG, namespace: NS, target_kind: "document", target_key: URI });
    expect(read[0]).not.toHaveProperty("agent");
  });
});
