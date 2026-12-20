import {
  forwardRef,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type MutableRefObject,
  type ReactElement,
  type ReactNode,
  type Ref,
  type SyntheticEvent,
} from "react";
import { flushSync } from "react-dom";
import { Slot } from "@radix-ui/react-slot";
import { Tooltip } from "@clickhouse/click-ui/Tooltip";

/**
 * Tip — the one tooltip: Click UI's Tooltip with its arrow. The child is the trigger
 * (`asChild`), so it must be a focusable element or forward its ref; a tooltip that only
 * opens on hover is not reachable from the keyboard. Never a native `title`: it never
 * shows on touch or to keyboard focus.
 *
 * The open tooltip is the trigger's accessible description, unless it is the child's
 * `aria-label`, the child points `aria-describedby` at a description of its own, or
 * `describes` is false: a tooltip that repeats the name, or a reason the child points
 * at, is not read twice.
 *
 * Under the provider main.tsx mounts (tests get the same one from src/test/rtl.tsx). Its
 * layer comes from styles.css, which lifts every Radix popper over dialogs and toasts.
 */

export interface TipProps {
  content: ReactNode;
  children: ReactElement;
  side?: "top" | "right" | "bottom" | "left";
  /** Keep the tooltip shut, for callers that toggle it. The child stays mounted (and keeps
   *  its focus) either way. */
  disabled?: boolean;
  /** False when the child's name or its own description already says what the tooltip
   *  says. */
  describes?: boolean;
}

export function Tip({ content, children, side = "top", disabled = false, describes = true }: TipProps) {
  // Controlled for its whole life: Click UI's `disabled` alone would switch Radix between
  // controlled and uncontrolled, and Radix would keep an open state from before the switch.
  // While off, the hover and focus that open it never reach Radix: an open Radix cannot show
  // would still make the next tip skip its delay. Each change renders at once, because
  // Radix compares a close with the `open` it last rendered and drops it if that is false.
  const [open, setOpen] = useState(false);
  if (disabled && open) setOpen(false); // an open state from before it was turned off
  // Radix's tooltip is drawn when the control is first reached, beside it rather than around
  // it, so the control is the same element before and after. A closed Radix tooltip is a few
  // components and effects per control, drawn twice (its anchor is set from a ref): in a
  // list where each row holds several tips, that was close to half of the page's React
  // render time. The event that reaches the control first draws the tooltip and is then
  // handed to Radix's own handler, so Radix sees every event it would have seen.
  const [reached, setReached] = useState(false);
  const radix = useRef<RadixTriggerProps | null>(null);
  // The first event, kept until Radix is drawn: at once, unless the event came while React
  // was rendering (a focus moved in an effect), when the draw waits for that render.
  const first = useRef<[RadixHandler, SyntheticEvent] | null>(null);
  const relay = (name: RadixHandler, event: SyntheticEvent) => radix.current?.[name]?.(event);
  const deliver = () => {
    const kept = first.current;
    if (!kept || !radix.current) return;
    first.current = null;
    relay(...kept);
  };
  const reach = (name: RadixHandler, event: SyntheticEvent) => {
    if (reached) return relay(name, event);
    first.current = [name, event];
    flushSync(() => setReached(true));
    deliver();
  };
  // A pointer that left, or a focus that moved on, before the draw opens nothing.
  const leave = (name: RadixHandler, event: SyntheticEvent) => {
    if (reached) relay(name, event);
    else first.current = null;
  };
  useLayoutEffect(() => {
    if (reached) deliver();
  }, [reached]);
  const own = children.props as { "aria-label"?: unknown; "aria-describedby"?: string };
  return [
    reached && (
      <Tooltip key="tooltip" open={open} onOpenChange={(next) => flushSync(() => setOpen(next))}>
        <Tooltip.Trigger asChild>
          <Relay to={radix} />
        </Tooltip.Trigger>
        <Tooltip.Content side={side} collisionPadding={8} maxWidth="320px" showArrow>
          {content}
        </Tooltip.Content>
      </Tooltip>
    ),
    <Trigger
      key="trigger"
      radix={radix}
      quiet={!describes || own["aria-label"] === content || own["aria-describedby"]}
      onPointerMove={(e) => {
        if (disabled) skipRadix(e);
        reach("onPointerMove", e);
      }}
      onPointerDown={(e) => reach("onPointerDown", e)}
      onFocus={(e) => {
        if (disabled) skipRadix(e);
        reach("onFocus", e);
      }}
      onPointerLeave={(e) => leave("onPointerLeave", e)}
      onBlur={(e) => leave("onBlur", e)}
      onClick={(e) => leave("onClick", e)}
    >
      {children}
    </Trigger>,
  ];
}

type RadixHandler = "onPointerMove" | "onPointerLeave" | "onPointerDown" | "onFocus" | "onBlur" | "onClick";

/** What Radix's trigger hands its child: its ref, `data-state`, the open content's id in
 *  `aria-describedby`, and its handlers. */
type RadixTriggerProps = {
  ref: Ref<HTMLElement>;
  "data-state"?: string;
  "aria-describedby"?: string;
} & Partial<Record<RadixHandler, (event: SyntheticEvent) => void>>;

// Radix's trigger as a child that draws nothing: it keeps what Radix hands it for the
// control drawn beside the tooltip. It renders before that control (its tooltip is the
// first sibling), so the control reads what this render handed over.
const Relay = forwardRef<HTMLElement, { to: MutableRefObject<RadixTriggerProps | null> }>(function Relay(
  { to, ...props },
  ref,
) {
  to.current = { ...(props as Omit<RadixTriggerProps, "ref">), ref };
  return null;
});

// Radix hands the trigger the open content's id, and its Slot joins that to the child's
// own `aria-describedby` rather than letting the child's replace it: a quiet trigger
// drops the id.
const Trigger = forwardRef<
  HTMLElement,
  ComponentPropsWithoutRef<typeof Slot> & {
    radix: MutableRefObject<RadixTriggerProps | null>;
    quiet: boolean | string | undefined;
  }
>(({ radix, quiet, ...props }, ref) => {
  const handed = radix.current;
  return (
    <Slot
      {...props}
      data-state={handed?.["data-state"]}
      aria-describedby={quiet ? undefined : handed?.["aria-describedby"]}
      ref={(node: HTMLElement | null) => {
        setRef(ref, node);
        setRef(handed?.ref, node);
      }}
    />
  );
});

function setRef<T>(ref: Ref<T> | undefined, value: T | null) {
  if (typeof ref === "function") ref(value);
  else if (ref) (ref as MutableRefObject<T | null>).current = value;
}

// Radix's trigger handlers skip an event the child already marked as handled.
function skipRadix(event: SyntheticEvent) {
  event.preventDefault();
}
