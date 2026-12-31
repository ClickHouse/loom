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
  const radix = useRef<RadixTriggerProps>();
  // The event kept for Radix: handed over at once, unless it came while React was rendering
  // (a focus moved in an effect) and the draw waits for that render.
  const kept = useRef<[RadixHandler, SyntheticEvent]>();
  // True while a handler draws the tooltip. The handler hands the event over itself once the
  // draw is done: in development Strict Mode, React unmounts and remounts the new tooltip
  // inside that draw, and the unmount clears an open timer Radix had already started.
  const drawing = useRef(false);
  const deliver = () => {
    const event = kept.current;
    if (event && radix.current) {
      kept.current = undefined;
      radix.current[event[0]]?.(event[1]);
    }
  };
  useLayoutEffect(() => {
    if (reached && !drawing.current) deliver();
  }, [reached]);
  const handlers = Object.fromEntries(
    HANDLERS.map((name, i) => [
      name,
      (event: SyntheticEvent) => {
        if (disabled && i < 2) skipRadix(event);
        // The latest event is kept: a pointer that left, a click or a focus that moved on
        // before the draw replaces the one that would have opened it.
        kept.current = [name, event];
        if (!reached && i < 3) {
          drawing.current = true;
          try {
            flushSync(() => setReached(true));
          } finally {
            drawing.current = false;
          }
        }
        deliver();
      },
    ]),
  );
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
      {...handlers}
    >
      {children}
    </Trigger>,
  ];
}

// Radix's trigger handlers the control passes on. The first two open the tooltip and do not
// reach Radix while the tip is off; the first three draw it.
const HANDLERS = ["onPointerMove", "onFocus", "onPointerDown", "onPointerLeave", "onBlur", "onClick"] as const;
type RadixHandler = (typeof HANDLERS)[number];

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
const Relay = forwardRef<HTMLElement, { to: MutableRefObject<RadixTriggerProps | undefined> }>((props, ref) => {
  props.to.current = { ...props, ref } as RadixTriggerProps;
  return null;
});

// Radix hands the trigger the open content's id, and its Slot joins that to the child's
// own `aria-describedby` rather than letting the child's replace it: a quiet trigger
// drops the id.
function Trigger({
  radix,
  quiet,
  ...props
}: ComponentPropsWithoutRef<typeof Slot> & {
  radix: MutableRefObject<RadixTriggerProps | undefined>;
  quiet: boolean | string | undefined;
}) {
  const handed = radix.current;
  return (
    <Slot
      {...props}
      data-state={handed?.["data-state"]}
      aria-describedby={quiet ? undefined : handed?.["aria-describedby"]}
      ref={handed?.ref}
    />
  );
}

// Radix's trigger handlers skip an event the child already marked as handled.
function skipRadix(event: SyntheticEvent) {
  event.preventDefault();
}
