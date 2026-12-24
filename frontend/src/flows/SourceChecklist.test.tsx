/**
 * The checklist names each step this build knows by its words, and any other step by its
 * name, one named like an inherited property included.
 */
import { cleanup, render, screen, within } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { SourceChecklist } from "./SourceChecklist";

afterEach(cleanup);

describe("SourceChecklist", () => {
  it("names a step this build does not know by its name", () => {
    render(
      <SourceChecklist
        lines={[
          { name: "private_repositories", outcome: "passed", detail: "" },
          { name: "constructor", outcome: "attention", detail: "" },
          { name: "later", outcome: "refused", detail: "" },
        ]}
      />,
    );
    const lines = within(screen.getByRole("list", { name: "Checks" })).getAllByRole("listitem");
    expect(lines.map((l) => l.textContent)).toEqual([
      "Private repositories: Passed.",
      "constructor: Needs attention.",
      "later: Refused.",
    ]);
  });
});
