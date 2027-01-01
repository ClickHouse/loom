import { useState } from "react";
import { cleanup, render, screen, within } from "../../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { axeViolations } from "../../test/axe";
import { NamespaceChecks } from "./NamespaceChecks";

afterEach(cleanup);

/** The group over `names`, holding its own ticks as a dialog does. */
function Group({ names, hint }: { names: string[]; hint?: string }) {
  const [chosen, setChosen] = useState<string[]>([]);
  return <NamespaceChecks names={names} chosen={chosen} onChange={setChosen} hint={hint} />;
}

const group = () => screen.getByRole("group", { name: "Namespaces" });
const boxes = () => within(group()).queryAllByRole("checkbox");
/** The boxes named `names`, in that order: what `boxes()` equals when the group lists them so. */
const named = (names: string[]) => names.map((name) => within(group()).getByRole("checkbox", { name }));

describe("NamespaceChecks", () => {
  // Fails when a short list gets a filter, when the filter matches by case, when it hides a
  // ticked name, or when a group with no box to show loses its name or says nothing.
  it("shows no filter for ten names and one past ten, which keeps a ticked name listed", async () => {
    const ten = Array.from({ length: 10 }, (_, i) => `ns${i}`);
    const short = render(<Group names={ten} hint="The namespaces of the org." />);
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(boxes()).toEqual(named(ten));
    expect(group()).toHaveAccessibleDescription("The namespaces of the org.");
    expect(await axeViolations(short.container)).toEqual([]);
    cleanup();

    const { container } = render(<Group names={["api", "team-api", ...ten.slice(0, 9)]} />);
    const filter = screen.getByRole("textbox", { name: "Filter namespaces" });
    expect(boxes()).toHaveLength(11);
    await userEvent.type(filter, " API ");
    expect(boxes()).toEqual(named(["api", "team-api"]));
    await userEvent.click(screen.getByRole("checkbox", { name: "team-api" }));
    await userEvent.clear(filter);
    await userEvent.type(filter, "zz");
    expect(boxes()).toEqual(named(["team-api"]));
    expect(screen.getByRole("checkbox", { name: "team-api" })).toBeChecked();
    expect(await axeViolations(container)).toEqual([]);

    // Nothing ticked and a text no name contains: the group keeps its name and says so.
    await userEvent.click(screen.getByRole("checkbox", { name: "team-api" }));
    expect(boxes()).toEqual([]);
    expect(within(group()).getByText("No namespace matches.")).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    cleanup();

    const none = render(<Group names={[]} />);
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(group()).not.toHaveAccessibleDescription();
    expect(within(group()).getByText("No namespaces to choose from.")).toBeInTheDocument();
    expect(await axeViolations(none.container)).toEqual([]);
  });
});
