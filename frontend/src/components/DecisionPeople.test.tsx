import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import type { DecisionBasis } from "../api";
import { BASIS_WORDS } from "../lib/decisionWords";
import { DecisionPeople, PEOPLE_UNREAD_LINE } from "./DecisionPeople";

// Who decided, who owns the decision and when it is due, each with how it is known.

afterEach(cleanup);

describe("DecisionPeople", () => {
  it.each(Object.entries(BASIS_WORDS))("labels a %s field with its basis as text", (basis, words) => {
    render(<DecisionPeople people={{ owner: "Ben", owner_basis: basis as DecisionBasis }} />);
    expect(screen.getByText("“Ben”")).toBeInTheDocument();
    expect(screen.getByText(words)).toBeInTheDocument();
  });

  it("shows the fields the record holds, in order, a due date as a date", () => {
    const { container } = render(
      <DecisionPeople
        people={{
          decision_maker: "Ana",
          decision_maker_basis: "stated",
          owner: "Ben",
          owner_basis: "field",
          due: "2026-12-01",
          due_basis: "stated",
        }}
      />,
    );
    const terms = [...container.querySelectorAll("dt")].map((dt) => dt.textContent);
    expect(terms).toEqual(["Decision maker", "Owner", "Due"]);
    expect(screen.getByText("Dec 1, 2026")).toBeInTheDocument();
  });

  it("opens each role's definition on keyboard focus, naming the role by it", async () => {
    render(<DecisionPeople people={{ decision_maker: "Ana", owner: "Ben" }} />);
    const [maker, owner] = screen.getAllByRole("note");
    await userEvent.tab();
    expect(maker).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Decision maker: who the sources say decided");
    expect(maker).toHaveAccessibleDescription("Decision maker: who the sources say decided");
    await userEvent.tab();
    expect(owner).toHaveFocus();
    expect(owner).toHaveAccessibleDescription("Owner: who the sources say carries it out");
  });

  it("says the fields went unread in their place, with no basis label", () => {
    render(
      <DecisionPeople
        people={{ owner: "Ben", owner_basis: "stated" }}
        degraded={["decision_trust: people_unread (TimeoutError)"]}
      />,
    );
    expect(screen.getByText(PEOPLE_UNREAD_LINE)).toBeInTheDocument();
    expect(screen.queryByText("“Ben”")).toBeNull();
    expect(screen.queryByText(BASIS_WORDS.stated)).toBeNull();
  });

  it("shows nothing for a record that holds no people field", () => {
    expect(render(<DecisionPeople people={{}} />).container).toBeEmptyDOMElement();
  });

  it("says beside a lead which person no one confirmed", () => {
    render(
      <DecisionPeople
        leads
        people={{ decision_maker: "Ana", decision_maker_basis: "reviewed", owner: "Ben", owner_basis: "asserted" }}
      />,
    );
    expect(screen.getByText("Owner not confirmed")).toBeInTheDocument();
    expect(screen.queryByText("Decision maker not confirmed")).toBeNull();
  });
});
