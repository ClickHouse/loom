import { StrictMode, useLayoutEffect, useRef } from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { act, fireEvent, render, screen, waitFor } from "../../test/rtl";
import { Tip } from "./Tooltip";

describe("Tip", () => {
  // A goal or label gains or loses its tooltip as it is cut off or fits again (a resize, a
  // zoom); the control must stay mounted through that, or its focus falls to the page.
  it("keeps its child mounted, focus included, as it turns on and off", () => {
    const { rerender } = render(
      <Tip content="the whole goal" disabled>
        <button type="button">Triage</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "Triage" });
    button.focus();
    rerender(
      <Tip content="the whole goal">
        <button type="button">Triage</button>
      </Tip>,
    );
    expect(screen.getByRole("button", { name: "Triage" })).toBe(button);
    expect(button).toHaveFocus();
  });
});

describe("Tip, turned off while open", () => {
  // Turning the tip off while it is open and back on later must not reopen it on its own:
  // the tooltip stays controlled for its whole life (React warns on a switch).
  it("does not reopen by itself once turned back on", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const { rerender } = render(
      <Tip content="the whole goal">
        <button type="button">Triage</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "Triage" });
    act(() => button.focus());
    fireEvent.focus(button);
    expect(await screen.findAllByText("the whole goal")).not.toHaveLength(0);
    rerender(
      <Tip content="the whole goal" disabled>
        <button type="button">Triage</button>
      </Tip>,
    );
    act(() => button.blur());
    fireEvent.blur(button);
    rerender(
      <Tip content="the whole goal">
        <button type="button">Triage</button>
      </Tip>,
    );
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(errors.mock.calls.flat().join(" ")).not.toMatch(/controlled to uncontrolled|uncontrolled to controlled/);
    errors.mockRestore();
  });
});

describe("Tip, hovered or focused while off", () => {
  // Radix reports the open but never the close while the tip is off (the close equals the
  // controlled false), so a stored open would show the tip by itself once turned back on.
  it("does not open by itself once turned on", async () => {
    const { rerender } = render(
      <Tip content="Memories" disabled>
        <button type="button">Memories</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "Memories" });
    act(() => button.focus());
    fireEvent.focus(button);
    act(() => button.blur());
    fireEvent.blur(button);
    fireEvent.pointerMove(button);
    fireEvent.pointerLeave(button);
    rerender(
      <Tip content="Memories">
        <button type="button">Memories</button>
      </Tip>,
    );
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});

describe("Tip, opened and closed in one go", () => {
  // A click right after the tip opened (Radix opens at once just after another tip closed)
  // closes it before React has rendered the open; the close must still land.
  it("stays closed after a focus and a click in the same tick", () => {
    render(
      <Tip content="Collapse sidebar">
        <button type="button">Collapse</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "Collapse" });
    act(() => {
      fireEvent.focus(button);
      fireEvent.click(button);
    });
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});

describe("Tip, while off", () => {
  // A tip that is off must not count as an open tooltip, or the next tip skips its delay.
  it("leaves the next tip its delay", () => {
    render(
      <>
        <Tip content="Memories" disabled>
          <button type="button">Memories</button>
        </Tip>
        <Tip content="Collapse sidebar">
          <button type="button">Collapse</button>
        </Tip>
      </>,
    );
    fireEvent.focus(screen.getByRole("button", { name: "Memories" }));
    fireEvent.pointerMove(screen.getByRole("button", { name: "Collapse" }));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("leaves the next tip its delay after a hover longer than the delay", async () => {
    render(
      <>
        <Tip content="Memories" disabled>
          <button type="button">Memories</button>
        </Tip>
        <Tip content="Collapse sidebar">
          <button type="button">Collapse</button>
        </Tip>
      </>,
    );
    fireEvent.pointerMove(screen.getByRole("button", { name: "Memories" }), { pointerType: "mouse" });
    await act(() => new Promise((r) => setTimeout(r, 400)));
    fireEvent.pointerMove(screen.getByRole("button", { name: "Collapse" }), { pointerType: "mouse" });
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});

describe("TipTarget", () => {
  it("stays one element as its tooltip turns on and off, a stop only while it has one", async () => {
    const { TipTarget } = await import("./TipTarget");
    const { rerender } = render(
      <TipTarget tip="the whole label" disabled>
        label
      </TipTarget>,
    );
    const el = screen.getByText("label");
    expect(el).not.toHaveAttribute("tabindex");
    expect(el).not.toHaveAttribute("role");
    rerender(<TipTarget tip="the whole label">label</TipTarget>);
    expect(screen.getByText("label")).toBe(el);
    expect(el).toHaveAttribute("tabindex", "0");
    expect(el).toHaveAttribute("role", "note");
  });
});

describe("Tip, before it is first reached", () => {
  // Radix's tooltip is drawn when the control is first reached, beside it: a long list draws
  // no closed tooltip per control, and the control is the same element before and after.
  const delay = () => act(() => new Promise((r) => setTimeout(r, 400)));

  it("draws no Radix tooltip until then", () => {
    render(
      <Tip content="2 December 2026, 10:00">
        <button type="button">2h ago</button>
      </Tip>,
    );
    expect(screen.getByRole("button", { name: "2h ago" })).not.toHaveAttribute("data-state");
  });

  it("draws nothing for a pointer that leaves before it moves, as under a scrolled list", () => {
    render(
      <Tip content="2 December 2026, 10:00">
        <button type="button">2h ago</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "2h ago" });
    fireEvent.pointerLeave(button, { pointerType: "mouse" });
    fireEvent.blur(button);
    expect(button).not.toHaveAttribute("data-state");
  });

  it("opens on the first pointer move and keeps the same element", async () => {
    render(
      <Tip content="2 December 2026, 10:00">
        <button type="button">2h ago</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "2h ago" });
    fireEvent.pointerMove(button, { pointerType: "mouse" });
    expect(screen.getByRole("button", { name: "2h ago" })).toBe(button);
    expect(button).toHaveAttribute("data-state", "closed");
    await delay();
    expect(screen.getByRole("tooltip")).toHaveTextContent("2 December 2026, 10:00");
    expect(button).toHaveAttribute("aria-describedby");
  });

  it("opens on the first pointer move under Strict Mode, as main.tsx renders it", async () => {
    // Strict Mode unmounts and remounts the tooltip the first move draws; that unmount clears
    // any open timer Radix started, so the move must reach Radix after it.
    render(
      <StrictMode>
        <Tip content="2 December 2026, 10:00">
          <button type="button">2h ago</button>
        </Tip>
      </StrictMode>,
    );
    const button = screen.getByRole("button", { name: "2h ago" });
    fireEvent.pointerMove(button, { pointerType: "mouse" });
    await delay();
    expect(button).toHaveAttribute("data-state", "delayed-open");
    expect(screen.getByRole("tooltip")).toHaveTextContent("2 December 2026, 10:00");
  });

  it("hands Radix the control, so a scroll under it closes the tooltip", async () => {
    const { container } = render(
      <div>
        <Tip content="2 December 2026, 10:00">
          <button type="button">2h ago</button>
        </Tip>
      </div>,
    );
    fireEvent.pointerMove(screen.getByRole("button", { name: "2h ago" }), { pointerType: "mouse" });
    await delay();
    expect(screen.getByRole("tooltip")).toHaveTextContent("2 December 2026, 10:00");
    fireEvent.scroll(container.firstElementChild as HTMLElement);
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  });

  it("opens on the first keyboard focus and keeps the focus", async () => {
    render(
      <Tip content="2 December 2026, 10:00">
        <button type="button">2h ago</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "2h ago" });
    act(() => button.focus());
    expect(screen.getByRole("button", { name: "2h ago" })).toBe(button);
    expect(button).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("2 December 2026, 10:00");
  });

  it("lands a first click on the control's own handler", async () => {
    const onClick = vi.fn();
    const user = userEvent.setup();
    render(
      <Tip content="More actions">
        <button type="button" onClick={onClick}>
          More
        </button>
      </Tip>,
    );
    await user.click(screen.getByRole("button", { name: "More" }));
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("opens nothing on the focus a touch press gives", async () => {
    render(
      <Tip content="More actions">
        <button type="button">More</button>
      </Tip>,
    );
    const button = screen.getByRole("button", { name: "More" });
    fireEvent.pointerDown(button, { pointerType: "touch" });
    act(() => button.focus());
    await delay();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  // A focus moved while React renders (in an effect, as a dialog hands focus back) draws
  // the tooltip once that render is done.
  function FocusedOnMount({ moveOn }: { moveOn: boolean }) {
    const more = useRef<HTMLButtonElement>(null);
    const next = useRef<HTMLButtonElement>(null);
    useLayoutEffect(() => {
      more.current?.focus();
      if (moveOn) next.current?.focus();
    }, [moveOn]);
    return (
      <>
        <Tip content="More actions">
          <button ref={more} type="button">
            More
          </button>
        </Tip>
        <button ref={next} type="button">
          Next
        </button>
      </>
    );
  }

  it("opens on a focus given while React renders", async () => {
    render(<FocusedOnMount moveOn={false} />);
    expect(screen.getByRole("button", { name: "More" })).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("More actions");
  });

  it("opens nothing for such a focus that moved on before the tooltip was drawn", async () => {
    render(<FocusedOnMount moveOn />);
    expect(screen.getByRole("button", { name: "Next" })).toHaveFocus();
    await delay();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("opens nothing on a focus the child marks as handled", async () => {
    render(
      <Tip content="More actions">
        <button type="button" onFocus={(e) => e.preventDefault()}>
          More
        </button>
      </Tip>,
    );
    act(() => screen.getByRole("button", { name: "More" }).focus());
    await delay();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
