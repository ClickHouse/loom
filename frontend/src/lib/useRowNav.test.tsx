import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "../test/rtl";
import { ListRow } from "../components/ui/ListRow";
import { useRowNav } from "./useRowNav";

function List({
  names = ["one", "two", "three"],
  onOpen = (_: string) => {},
  controls = false,
  source = false,
  // The row drawn with a field in place of its open button.
  editing = "",
  viewPlacesFocus = false,
}) {
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const listRef = useRowNav({ viewPlacesFocus });
  return (
    <>
      <button type="button">Before</button>
      <div ref={listRef}>
        {names.map((n) => (
          <ListRow
            key={n}
            leading={
              <input
                type="checkbox"
                aria-label={`Select ${n}`}
                checked={checked.has(n)}
                onChange={() =>
                  setChecked((s) => {
                    const next = new Set(s);
                    next.has(n) ? next.delete(n) : next.add(n);
                    return next;
                  })
                }
              />
            }
          >
            {n === editing ? (
              <input aria-label={`Rename ${n}`} />
            ) : (
              <button type="button" data-row-open="" onClick={() => onOpen(n)}>
                {n}
              </button>
            )}
            {controls && (
              <>
                <button type="button">{`tag ${n}`}</button>
                <button type="button">{`Actions for ${n}`}</button>
              </>
            )}
            {source && (
              // biome-ignore lint/a11y/noNoninteractiveTabindex: a scroll region, as the change diagram's source
              <section aria-label={`Source of ${n}`} tabIndex={0} data-own-keys="">
                text
              </section>
            )}
          </ListRow>
        ))}
      </div>
      <button type="button">After</button>
    </>
  );
}

const open = (n: string) => screen.getByRole("button", { name: n });

describe("useRowNav", () => {
  afterEach(cleanup);

  it("is one tab stop that follows the focused row", async () => {
    render(<List />);
    expect(open("one")).toHaveAttribute("tabindex", "0");
    expect(open("two")).toHaveAttribute("tabindex", "-1");
    expect(screen.getByLabelText("Select one")).toHaveAttribute("tabindex", "-1");
    const user = userEvent.setup();
    await user.tab();
    await user.tab();
    expect(open("one")).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(open("two")).toHaveFocus();
    expect(open("two")).toHaveAttribute("tabindex", "0");
    expect(open("one")).toHaveAttribute("tabindex", "-1");
    // Tab leaves the list, Shift+Tab comes back to the row it left from.
    await user.tab({ shift: true });
    expect(screen.getByRole("button", { name: "Before" })).toHaveFocus();
    await user.tab();
    expect(open("two")).toHaveFocus();
  });

  it("moves with the arrows, and jumps with Home/End", async () => {
    render(<List />);
    const user = userEvent.setup();
    await user.keyboard("{ArrowDown}");
    expect(open("one")).toHaveFocus();
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(open("three")).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(open("three")).toHaveFocus();
    await user.keyboard("{ArrowUp}{ArrowUp}{ArrowUp}");
    expect(open("one")).toHaveFocus();
    await user.keyboard("{End}");
    expect(open("three")).toHaveFocus();
    await user.keyboard("{Home}");
    expect(open("one")).toHaveFocus();
  });

  // The ring goes round the whole row, so the row is what must come into view.
  it("scrolls the row into view, not its open button", async () => {
    // jsdom has no scrollIntoView: each element records its own call.
    const scrolled: Element[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this);
    };
    try {
      render(<List />);
      const user = userEvent.setup();
      await user.keyboard("{ArrowDown}{ArrowDown}");
      expect(open("two")).toHaveFocus();
      expect(scrolled).toEqual([open("one").closest(".list-row"), open("two").closest(".list-row")]);
    } finally {
      // biome-ignore lint/performance/noDelete: the property must be gone again, not undefined
      delete (Element.prototype as Partial<Element>).scrollIntoView;
    }
  });

  it("leaves the arrows to a control outside the list", async () => {
    render(<List />);
    screen.getByRole("button", { name: "Before" }).focus();
    await userEvent.keyboard("{ArrowDown}{End}");
    expect(screen.getByRole("button", { name: "Before" })).toHaveFocus();
  });

  // The dashboard has no keyboard shortcuts: j and k are keys like any other.
  it("does not move on j or k", async () => {
    render(<List />);
    open("one").focus();
    await userEvent.keyboard("jk");
    expect(open("one")).toHaveFocus();
    await userEvent.keyboard("j");
    expect(open("one")).toHaveFocus();
  });

  it("opens with Enter and toggles the row's checkbox with Space", async () => {
    const opened: string[] = [];
    render(<List onOpen={(n) => opened.push(n)} />);
    const user = userEvent.setup();
    await user.keyboard("{ArrowDown}{ArrowDown} ");
    expect(screen.getByLabelText("Select two")).toBeChecked();
    expect(opened).toEqual([]);
    expect(open("two")).toHaveFocus();
    await user.keyboard(" ");
    expect(screen.getByLabelText("Select two")).not.toBeChecked();
    await user.keyboard("{Enter}");
    expect(opened).toEqual(["two"]);
  });

  it("keeps one tab stop as rows change", () => {
    const { rerender } = render(<List names={["one", "two"]} />);
    rerender(<List names={["zero", "one", "two"]} />);
    return Promise.resolve().then(() => {
      const stops = screen.getAllByRole("button").filter((b) => b.hasAttribute("data-row-open") && b.tabIndex === 0);
      expect(stops.map((b) => b.textContent)).toEqual(["one"]);
      expect(open("zero")).toHaveAttribute("tabindex", "-1");
    });
  });

  // Only the current row's controls are reachable with Tab, after its open button: every
  // other row's tag chips and menu triggers are out of the tab order too.
  it("keeps the controls of every row but the current one out of the tab order", async () => {
    render(<List controls />);
    const user = userEvent.setup();
    screen.getByRole("button", { name: "Before" }).focus();
    const stops: string[] = [];
    for (let i = 0; i < 4; i++) {
      await user.tab();
      stops.push(document.activeElement?.textContent ?? "");
    }
    expect(stops).toEqual(["one", "tag one", "Actions for one", "After"]);
    expect(screen.getByRole("button", { name: "tag two" })).toHaveAttribute("tabindex", "-1");
    // The current row moves with the arrows, and its controls with it.
    open("one").focus();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByRole("button", { name: "tag one" })).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("button", { name: "tag two" })).not.toHaveAttribute("tabindex");
    await user.tab();
    expect(screen.getByRole("button", { name: "tag two" })).toHaveFocus();
  });

  it("leaves the arrows and Home/End to a scroll region in a row", () => {
    render(<List source />);
    const region = screen.getByRole("region", { name: "Source of two" });
    region.focus();
    for (const key of ["ArrowDown", "ArrowUp", "Home", "End"]) {
      // Not prevented, so the browser scrolls the region.
      expect(fireEvent.keyDown(region, { key })).toBe(true);
      expect(region).toHaveFocus();
    }
  });

  it("makes a row current when one of its controls takes the focus", () => {
    render(<List controls />);
    screen.getByRole("button", { name: "Actions for three" }).focus();
    expect(open("three")).toHaveAttribute("tabindex", "0");
    expect(open("one")).toHaveAttribute("tabindex", "-1");
    expect(screen.getByRole("button", { name: "Actions for one" })).toHaveAttribute("tabindex", "-1");
  });
});

// A repaint takes the current row out of the list. The hook answers once the rows changed.
describe("useRowNav when the current row leaves", () => {
  afterEach(cleanup);
  const changed = () => Promise.resolve();

  it("hands the focus to the row after a focused row that leaves", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    rerender(<List names={["one", "three"]} />);
    await changed();
    // Fails when the focus falls to the page and the first row is the tab stop.
    expect(open("three")).toHaveFocus();
    expect(open("three")).toHaveAttribute("tabindex", "0");
    expect(open("one")).toHaveAttribute("tabindex", "-1");
  });

  it("hands it to the row before a focused row that was the last", async () => {
    const { rerender } = render(<List />);
    open("three").focus();
    rerender(<List names={["one", "two"]} />);
    await changed();
    expect(open("two")).toHaveFocus();
    expect(open("two")).toHaveAttribute("tabindex", "0");
  });

  it("hands it to the row after, past a row that came before it", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    rerender(<List names={["zero", "one", "three"]} />);
    await changed();
    // The place is told by the rows that stay, not by a count of rows.
    expect(open("three")).toHaveFocus();
  });

  it("hands over the focus a control of the row held, with the row's controls", async () => {
    const { rerender } = render(<List controls />);
    screen.getByRole("button", { name: "Actions for two" }).focus();
    rerender(<List controls names={["one", "three"]} />);
    await changed();
    expect(open("three")).toHaveFocus();
    expect(screen.getByRole("button", { name: "tag three" })).not.toHaveAttribute("tabindex");
    expect(screen.getByRole("button", { name: "tag one" })).toHaveAttribute("tabindex", "-1");
  });

  // Some browsers say that the focus left an element as they take it out of the page.
  it("hands the focus over when the row says it lost the focus as it leaves", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    fireEvent.focusOut(open("two"));
    rerender(<List names={["one", "three"]} />);
    await changed();
    expect(open("three")).toHaveFocus();
  });

  // The element stays the page's active one while its window is away.
  it("hands the focus over when the row leaves while the window is away", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    fireEvent.focusOut(open("two"));
    await changed();
    rerender(<List names={["one", "three"]} />);
    await changed();
    expect(open("three")).toHaveFocus();
  });

  it("moves no focus that something else took as the row left", async () => {
    const { rerender } = render(<List />);
    const before = screen.getByRole("button", { name: "Before" });
    open("two").focus();
    rerender(<List names={["one", "three"]} />);
    // As a view does that places the focus itself when it takes a row out.
    before.focus();
    await changed();
    expect(before).toHaveFocus();
  });

  it("moves no focus that was outside the list, and makes the row after the current one", async () => {
    const { rerender } = render(<List />);
    const before = screen.getByRole("button", { name: "Before" });
    open("two").focus();
    before.focus();
    await changed();
    rerender(<List names={["one", "three"]} />);
    await changed();
    expect(before).toHaveFocus();
    // Shift+Tab from After comes back to the row that took the place.
    expect(open("three")).toHaveAttribute("tabindex", "0");
    expect(open("one")).toHaveAttribute("tabindex", "-1");
  });

  it("moves no focus that left the row for the page", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    open("two").blur();
    await changed();
    rerender(<List names={["one", "three"]} />);
    await changed();
    expect(document.body).toHaveFocus();
  });

  it("moves no focus that fell from a control of a row that stays, when the row leaves later", async () => {
    const { rerender } = render(<List controls />);
    screen.getByRole("button", { name: "Actions for two" }).focus();
    rerender(<List />);
    await changed();
    expect(document.body).toHaveFocus();
    rerender(<List names={["one", "three"]} />);
    await changed();
    expect(document.body).toHaveFocus();
  });

  it("moves no focus when the list empties, nor when rows come to it again", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    rerender(<List names={[]} />);
    await changed();
    expect(document.body).toHaveFocus();
    rerender(<List names={["four", "five"]} />);
    await changed();
    expect(document.body).toHaveFocus();
    expect(open("four")).toHaveAttribute("tabindex", "0");
  });

  it("moves no focus when every row is replaced: the first row is the tab stop", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    rerender(<List names={["four", "five", "six"]} />);
    await changed();
    // No row stays to tell the place by; the page that replaced them places the focus.
    expect(document.body).toHaveFocus();
    expect(open("four")).toHaveAttribute("tabindex", "0");
  });

  it("moves no focus when the row stays and its open button leaves", async () => {
    const { rerender } = render(<List />);
    open("two").focus();
    rerender(<List editing="two" />);
    await changed();
    // The row turned into a form: the focus is its field's to take, not the next row's.
    expect(document.body).toHaveFocus();
    expect(open("one")).toHaveAttribute("tabindex", "0");
  });

  // Such a view's effect may run after the hook, and moves only a focus it finds on the page.
  it("moves no focus in a list whose view places it, and makes the row after the current one", async () => {
    const { rerender } = render(<List viewPlacesFocus />);
    open("two").focus();
    rerender(<List viewPlacesFocus names={["one", "three"]} />);
    await changed();
    expect(document.body).toHaveFocus();
    expect(open("three")).toHaveAttribute("tabindex", "0");
    expect(open("one")).toHaveAttribute("tabindex", "-1");
  });
});
