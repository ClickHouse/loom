// The Disclosures list names a disclosure's items only to a viewer every item's list admits;
// anyone else sees how many items came from each source.
import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { DisclosureRow } from "../../api/labels";
import { DisclosedItems } from "./LabelledOutputs";

const row = (over: Partial<DisclosureRow> = {}): DisclosureRow => ({
  memory_id: "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192",
  from_memory_id: "",
  op: "memory.update_by_id",
  person: "ada@example.com",
  disclosed_at: "2026-03-01T10:00:00Z",
  item_count: 2,
  items: null,
  sources: [],
  ...over,
});

describe("DisclosedItems", () => {
  afterEach(() => cleanup());

  it("names each item for an admitted viewer", () => {
    render(
      <DisclosedItems
        row={row({
          items: [
            { id: "knowledge:acl-a/https://docs.example.com/plan", title: "Launch plan" },
            { id: "knowledge:acl-a/https://docs.example.com/notes", title: "" },
          ],
        })}
      />,
    );
    expect(screen.getByText("Launch plan")).toBeVisible();
    expect(screen.getByText("knowledge:acl-a/https://docs.example.com/notes")).toBeVisible();
  });

  // Fails when a viewer the lists do not admit learns an item's name.
  it("counts items by source for any other viewer", () => {
    render(<DisclosedItems row={row({ sources: [{ source: "Team drive", count: 2 }] })} />);
    expect(screen.getByText("2 items from Team drive")).toBeVisible();
    expect(screen.queryByText(/docs\.example\.com/)).toBeNull();
  });

  // Fails when items an erasure took, or whose source is gone or unread, are said to come
  // from a source no longer registered.
  it("counts items whose source cannot be named apart", () => {
    render(
      <DisclosedItems
        row={row({
          sources: [
            { source: "", count: 1 },
            { source: "Team drive", count: 1 },
          ],
        })}
      />,
    );
    expect(screen.getByText("1 item whose source cannot be named, 1 item from Team drive")).toBeVisible();
  });
});
