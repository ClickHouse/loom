// A document's provenance line, and the links of a copied document drawn as text: the
// preview renders a document's text as plain text, so a link never becomes an anchor and
// its destination shows.
import { cleanup, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { DocumentText } from "../components/docs/DocumentText";
import { provenanceLine } from "./Documents";

afterEach(cleanup);

describe("provenanceLine", () => {
  it("names the class, the author kind and the evidence class", () => {
    expect(provenanceLine({ source_class: "imported", author_kind: "bot", evidence_class: "reported" })).toBe(
      "Imported · written by a bot · reported",
    );
  });

  it("leaves out what the read does not state", () => {
    expect(provenanceLine({ source_class: "external", author_kind: "", evidence_class: "" })).toBe("Read live");
    expect(provenanceLine({ source_class: "asserted", author_kind: "person" })).toBe("written by a person");
    expect(provenanceLine({})).toBe("");
  });
});

describe("a copied document's links", () => {
  it("are text with their destination, never an anchor", () => {
    const text = "See [the refund form](https://forms.example.com/refund) or <https://ci.example.com/42|run 42>.";
    const { container } = render(<DocumentText text={text} marks={[]} callout={() => null} />);
    expect(container.querySelector("a")).toBeNull();
    expect(screen.getByText(/forms\.example\.com\/refund/)).toBeTruthy();
    expect(screen.getByText(/ci\.example\.com\/42/)).toBeTruthy();
  });
});
