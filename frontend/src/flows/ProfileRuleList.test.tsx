import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "../test/rtl";
import { axeViolations } from "../test/axe";
import type { ProfileRule } from "../lib/sourceProfile";
import { PROFILE_RULE_KINDS } from "./profileRuleKinds";
import { ProfileRuleList } from "./ProfileRuleList";

const [LINKS, TRUST] = PROFILE_RULE_KINDS;
const FACETS = PROFILE_RULE_KINDS.find((k) => k.key === "facets")!;
const CUSTOMER: ProfileRule = {
  id: "customer",
  field: "customer",
  type: "keyword",
  rule: { kind: "field", path: "customer" },
};
const FIXED: ProfileRule = { id: "fixed_by", field: "fixed_by", relation: "fixed_by", to: "address" };
const PARENT: ProfileRule = { id: "parent", field: "parent", relation: "child_of", to: "address", reverse: true };

afterEach(() => cleanup());

/** The list with its rules held in state, as the editor holds them. */
function Held({
  kind = LINKS,
  initial,
  refusals,
  fieldClasses,
  onChange = () => {},
}: {
  kind?: (typeof PROFILE_RULE_KINDS)[number];
  initial: ProfileRule[];
  refusals?: ReadonlyMap<number, string>;
  fieldClasses?: readonly string[];
  onChange?: (rules: ProfileRule[]) => void;
}) {
  const [rules, setRules] = useState(initial);
  return (
    <ProfileRuleList
      kind={kind}
      rules={rules}
      refusals={refusals}
      fieldClasses={fieldClasses}
      onChange={(next) => {
        setRules(next);
        onChange(next);
      }}
    />
  );
}

const typeJson = (text: string) => {
  const field = screen.getByRole("textbox", { name: "Rule JSON" });
  fireEvent.change(field, { target: { value: text } });
  return field;
};

describe("ProfileRuleList", () => {
  it("shows each rule's id and summary", async () => {
    const { baseElement } = render(<Held initial={[FIXED, PARENT]} />);
    const rows = within(screen.getByRole("list")).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("fixed_by");
    expect(rows[0]).toHaveTextContent("fixed_by -> fixed_by (address)");
    expect(rows[1]).toHaveTextContent("parent -> child_of (address), reversed");
    expect(await axeViolations(baseElement)).toEqual([]);
  });

  it("adds a rule from the template and keeps the dialog open on JSON that is no rule", async () => {
    const changed = vi.fn();
    render(<Held initial={[]} onChange={changed} />);
    expect(screen.getByText("No rules.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Add rule to Field rules" }));
    const field = screen.getByRole("textbox", { name: "Rule JSON" });
    expect(JSON.parse((field as HTMLTextAreaElement).value)).toEqual(LINKS.template);
    typeJson("{not json");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByRole("textbox", { name: "Rule JSON" })).toHaveAccessibleDescription(/^Not valid JSON: /);
    typeJson(JSON.stringify({ ...FIXED, id: 7 }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByRole("textbox", { name: "Rule JSON" })).toHaveAccessibleDescription("A rule needs an id");
    expect(changed).not.toHaveBeenCalled();
    typeJson(JSON.stringify(FIXED));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(changed).toHaveBeenLastCalledWith([FIXED]);
    expect(within(screen.getByRole("list")).getByText("fixed_by -> fixed_by (address)")).toBeInTheDocument();
  });

  it("edits a rule through its row menu and removes another", async () => {
    const changed = vi.fn();
    render(<Held initial={[FIXED, PARENT]} onChange={changed} />);
    await userEvent.click(screen.getByRole("button", { name: "Actions for parent" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    const field = screen.getByRole("textbox", { name: "Rule JSON" });
    expect(JSON.parse((field as HTMLTextAreaElement).value)).toEqual(PARENT);
    typeJson(JSON.stringify({ ...PARENT, reverse: false }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(changed).toHaveBeenLastCalledWith([FIXED, { ...PARENT, reverse: false }]);
    await userEvent.click(screen.getByRole("button", { name: "Actions for fixed_by" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Remove" }));
    expect(changed).toHaveBeenLastCalledWith([{ ...PARENT, reverse: false }]);
  });

  it("shows a dry run's refusal under the row it names", () => {
    const text = "profile.links[1].relation: unknown relation";
    render(<Held initial={[FIXED, PARENT]} refusals={new Map([[1, text]])} />);
    const rows = within(screen.getByRole("list")).getAllByRole("listitem");
    expect(rows[1]).toHaveTextContent(text);
    expect(rows[0]).not.toHaveTextContent(text);
  });

  it("sets a facet rule's field class from the dialog and names it in the row", async () => {
    const changed = vi.fn();
    render(<Held kind={FACETS} initial={[CUSTOMER]} fieldClasses={["contact", "customer_id"]} onChange={changed} />);
    expect(screen.getByText("customer (keyword) from field")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Actions for customer" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    await userEvent.click(screen.getByLabelText("Field class"));
    // Click UI's Select items carry no option role; the item is its label.
    await userEvent.click(await screen.findByText("customer_id"));
    const field = screen.getByRole("textbox", { name: "Rule JSON" });
    expect(JSON.parse((field as HTMLTextAreaElement).value)).toEqual({ ...CUSTOMER, field_class: "customer_id" });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(changed).toHaveBeenLastCalledWith([{ ...CUSTOMER, field_class: "customer_id" }]);
    expect(screen.getByText("customer (keyword) from field, class customer_id")).toBeInTheDocument();
  });

  it("offers no field class where the list is given none", async () => {
    render(<Held initial={[FIXED]} />);
    await userEvent.click(screen.getByRole("button", { name: "Actions for fixed_by" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(screen.queryByLabelText("Field class")).not.toBeInTheDocument();
  });

  it("words a trust entry by the parts it sets and adds one from its template", async () => {
    const changed = vi.fn();
    render(<Held kind={TRUST} initial={[{ id: "own", rule: "closing_refs", author: "alice" }]} onChange={changed} />);
    expect(screen.getByText("rule closing_refs, author alice")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Add rule to Trust" }));
    const field = screen.getByRole("textbox", { name: "Rule JSON" });
    expect(JSON.parse((field as HTMLTextAreaElement).value)).toEqual(TRUST.template);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(changed).toHaveBeenLastCalledWith([{ id: "own", rule: "closing_refs", author: "alice" }, TRUST.template]);
  });
});
