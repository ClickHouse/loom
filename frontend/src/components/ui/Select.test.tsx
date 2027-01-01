import { useState } from "react";
import { expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "../../test/rtl";
import { axeViolations } from "../../test/axe";
import { Select } from "./Select";

const LONG = `team-${"x".repeat(200)}`;

function Status({ value: first, disabled }: { value?: string; disabled?: boolean }) {
  const [value, setValue] = useState(first);
  return (
    <Select
      value={value}
      onSelect={setValue}
      disabled={disabled}
      placeholder="Pick a status"
      triggerProps={{ "aria-label": "Status", "aria-describedby": "why" }}
    >
      <Select.Item value="">Every status</Select.Item>
      <Select.Item value="live">Live</Select.Item>
      <Select.Item value="long">{LONG}</Select.Item>
    </Select>
  );
}

it.each([
  ["the picked value", "live", "Status Live"],
  ["an empty value's own words", "", "Status Every status"],
  ["the placeholder while nothing is picked", undefined, "Status Pick a status"],
  ["a value too long to show whole", "long", `Status ${LONG}`],
  ["a value with no option", "retired", "Status retired"],
])("names the trigger by its field, then %s", async (_, value, name) => {
  const { container } = render(<Status value={value} />);
  expect(screen.getByRole("button")).toHaveAccessibleName(name);
  expect(await axeViolations(container)).toEqual([]);
});

it("follows the pick, and keeps the trigger's other attributes", async () => {
  render(
    <>
      <Status value="" />
      <span id="why">Filters the list</span>
    </>,
  );
  const trigger = screen.getByRole("button", { name: "Status Every status" });
  await userEvent.click(trigger);
  await userEvent.click(await screen.findByText("Live"));
  expect(trigger).toHaveAccessibleName("Status Live");
  expect(trigger).toHaveAccessibleDescription("Filters the list");
});

it("keeps the field's visible label as the name where it has one", () => {
  render(
    <Select id="agent" label="Agent" value="a">
      <Select.Item value="a">Ana</Select.Item>
    </Select>,
  );
  expect(screen.getByRole("button", { name: "Agent" })).toHaveTextContent("Ana");
});
