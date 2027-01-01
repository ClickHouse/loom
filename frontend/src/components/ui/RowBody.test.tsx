import { expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "../../test/rtl";
import { RowBody } from "./RowBody";

it("opens the row once, from its button and from a part lifted over it", async () => {
  const onOpen = vi.fn();
  const onLink = vi.fn();
  render(
    <RowBody>
      <button type="button" data-row-open="" onClick={onOpen}>
        prefs/coffee
      </button>
      <span>Protected</span>
      <button type="button" onClick={onLink}>
        More
      </button>
    </RowBody>,
  );
  await userEvent.click(screen.getByRole("button", { name: "prefs/coffee" }));
  expect(onOpen).toHaveBeenCalledTimes(1);
  await userEvent.click(screen.getByText("Protected"));
  expect(onOpen).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("button", { name: "prefs/coffee" })).toHaveFocus();
  await userEvent.click(screen.getByRole("button", { name: "More" }));
  expect(onLink).toHaveBeenCalledTimes(1);
  expect(onOpen).toHaveBeenCalledTimes(2);
});
