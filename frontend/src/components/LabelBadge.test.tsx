import { render, screen } from "../test/rtl";
import { describe, expect, it } from "vitest";
import { labelLine, LAPSE_WORDS } from "../lib/labelWords";
import { LabelBadge } from "./LabelBadge";

// A labelled row's badge: who else the row is hidden from, in a reader's words, and why a
// removal no longer holds.

describe("LabelBadge", () => {
  // Fails if a lapsed removal's namespace is left out, or its reason shows as a wire word.
  it("names each namespace and why a removal lapsed", async () => {
    render(
      <LabelBadge
        label={{ namespaces: ["legal"], person_only: false, lapsed: [{ namespace: "hr", reason: "everyone_revoked" }] }}
      />,
    );
    expect(
      await screen.findByText("Hidden from readers without: legal, hr (removal lapsed: everyone grant revoked)"),
    ).toBeInTheDocument();
    expect(screen.getByText("Labelled")).toBeInTheDocument();
  });

  // Fails if a reason the server names has no words, or the two the review names differ.
  it("has words for every reason", () => {
    expect(LAPSE_WORDS.target_public).toBe("made public");
    expect(LAPSE_WORDS.default_label_narrowed).toBe("removed from the default label");
    for (const words of Object.values(LAPSE_WORDS)) expect(words).not.toMatch(/_/);
    expect(
      labelLine({ namespaces: [], person_only: false, lapsed: [{ namespace: "eng", reason: "target_public" }] }),
    ).toBe("Hidden from readers without: eng (removal lapsed: made public)");
  });

  // Fails if a row with no label, or one that hides it from nobody named, shows a badge.
  it("shows nothing for a row no label hides", () => {
    const { container } = render(<LabelBadge label={undefined} />);
    expect(container).toBeEmptyDOMElement();
    expect(labelLine({ namespaces: [], person_only: false, lapsed: [] })).toBeNull();
    expect(labelLine({ namespaces: [], person_only: true, lapsed: [] })).toBe(
      "Hidden from readers other than its person",
    );
  });

  // Fails if a row's badge carries its words nowhere a screen reader reads.
  it("names the words in a row", async () => {
    render(<LabelBadge label={{ namespaces: ["legal"], person_only: false, lapsed: [] }} inRow />);
    expect(await screen.findByRole("img", { name: "Hidden from readers without: legal" })).toBeInTheDocument();
  });
});
