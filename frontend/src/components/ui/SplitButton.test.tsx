import { render, screen } from "../../test/rtl";
import { describe, expect, it } from "vitest";
import { SplitButton } from "./SplitButton";

describe("SplitButton", () => {
  it("names its menu half and puts it in the tab order", () => {
    render(
      <SplitButton
        menuLabel="More actions for acme/loom"
        onClick={() => {}}
        menu={[{ label: "Leave", onClick: () => {} }]}
      >
        Open
      </SplitButton>,
    );
    const menu = screen.getByRole("button", { name: "More actions for acme/loom" });
    expect(menu).toBeEnabled();
    expect(menu.tabIndex).toBe(0);
    expect(menu.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
  });

  it("takes the menu half out of the tab order while disabled", () => {
    render(
      <SplitButton menuLabel="More actions" disabled onClick={() => {}} menu={[{ label: "Leave", onClick: () => {} }]}>
        Open
      </SplitButton>,
    );
    const menu = screen.getByRole("button", { name: "More actions" });
    expect(menu).toBeDisabled();
    expect(menu).toHaveAttribute("aria-disabled", "true");
  });
});
