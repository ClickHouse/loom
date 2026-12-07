import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { EmptyState } from "./EmptyState";

describe("EmptyState", () => {
  it("folds its details behind a summary named by its words alone", () => {
    const { container } = render(<EmptyState icon="database" title="Nothing yet" details="How the list fills." />);
    const details = container.querySelector("details");
    expect(details?.open).toBe(false);
    expect(details?.querySelector("summary")?.textContent).toBe("How it works");
  });
});
