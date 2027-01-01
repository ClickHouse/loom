import { type RefObject, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useKeyboard } from "./hooks";

const OPEN = "[data-row-open]";
// A row: a ui/ListRow, or a table row whose open button carries data-row-open.
const ROW = ".list-row, tr";
const CHECK = '[role="checkbox"], input[type="checkbox"]';
const CONTROL = 'a[href], button, input, select, textarea, [tabindex], [role="button"]';
/** Marks a focusable scroll region inside a row, which keeps the arrows and Home/End to scroll. */
const OWN_KEYS = "[data-own-keys]";
/** Marks a row control this hook took out of the tab order; its value is the tabindex
 *  attribute the control had ("" for none), given back when its row is current again. */
const OUT = "data-rove-out";

export interface RowNavOptions {
  /** Off while a drawer or dialog over the list owns the keys, or the list is empty. */
  enabled?: boolean;
  /** In a dialog, listen only while focus is in this list. */
  local?: boolean;
  /** A detail panel that takes focus on selection. Its own controls keep their keys. */
  detail?: RefObject<HTMLElement>;
  /** The view places the focus a row held when it leaves, in an effect that can run after
   *  the commit that takes the row out: the hook hands the row's place on and moves no focus. */
  viewPlacesFocus?: boolean;
}

/**
 * Keyboard for a list of `ui/ListRow`s whose open buttons carry `data-row-open`: a roving
 * tabindex (Click UI's Table has no row keys), as the Tasks list moves. The list is one tab
 * stop (the row last focused, else the first), `↑/↓` move the focus from row to row,
 * `Home/End` jump to the ends, `Enter` opens the focused row (its button's own click),
 * and `Space` toggles the row's checkbox instead of opening it. Escape is the caller's (it
 * closes its drawer, or clears a selection). Returns the ref for the list's container.
 *
 * The arrows and `Home/End` move only from a row or the page itself (through `useKeyboard`,
 * which leaves fields alone), so a focused menu trigger or select keeps its own, and so does
 * a scroll region marked `data-own-keys`.
 *
 * Only the current row's controls (its tag chips, its menu) are tab stops, after its open
 * button; every other row's are out of the tab order, and a control that takes the focus
 * (a click) makes its row the current one. The checkboxes are never tab stops: `Space`
 * reaches them.
 *
 * A current row that leaves the list while other rows stay hands its place to the first row
 * after it that stays, or to the nearest before it when none after it does. That row takes
 * the focus too when the row that left held it and nothing else took it, so the focus does
 * not fall to the page. Rows that are all replaced, and a row that stays without its open
 * button, start at the first row with no focus moved: the view that changed them places it.
 * A view that places the focus of a row that leaves does it in a layout effect of the commit
 * that takes the row out, which runs before the hook. A view whose effect can run after that
 * commit (a passive effect, or one that waits for a later read) passes `viewPlacesFocus`:
 * the hook moves no focus, and the effect moves only a focus it finds on the page.
 */
export function useRowNav({
  enabled = true,
  detail,
  local,
  viewPlacesFocus = false,
}: RowNavOptions = {}): (el: HTMLElement | null) => void {
  const [list, setList] = useState<HTMLElement | null>(null);
  const stop = useRef<HTMLElement | null>(null);
  // Where the current row stands, kept for when it leaves: its row, and every open button
  // in order.
  const place = useRef<{ row: Element | null; order: HTMLElement[] }>({ row: null, order: [] });
  // The focus is on the current row.
  const held = useRef(false);

  const rows = useCallback((): HTMLElement[] => (list ? [...list.querySelectorAll<HTMLElement>(OPEN)] : []), [list]);

  // One tab stop: the current row's open button takes tabindex 0, every other row's -1,
  // and so do the other rows' controls. Re-applied as rows come and go (a page change, a
  // search), memoised rows included.
  const roveTo = useCallback(
    (target: HTMLElement | null) => {
      const all = rows();
      const current = target && all.includes(target) ? target : all[0];
      stop.current = current ?? null;
      place.current = { row: current ? rowOf(current) : null, order: all };
      for (const el of all) {
        el.tabIndex = el === current ? 0 : -1;
        for (const c of rowOf(el).querySelectorAll<HTMLElement>(CONTROL)) {
          if (c === el) continue;
          if (c.matches(CHECK)) c.tabIndex = -1;
          else if (el !== current && c.tabIndex >= 0) {
            c.setAttribute(OUT, c.getAttribute("tabindex") ?? "");
            c.tabIndex = -1;
          } else if (el === current && c.hasAttribute(OUT)) {
            const was = c.getAttribute(OUT);
            if (was) c.setAttribute("tabindex", was);
            else c.removeAttribute("tabindex");
            c.removeAttribute(OUT);
          }
        }
      }
    },
    [rows],
  );

  useEffect(() => {
    if (!list) return;
    // Focus on a row's open button or one of its controls makes that row the current one.
    const focusIsAt = (at: EventTarget | null) => {
      const el = at instanceof Element && list.contains(at) ? at : null;
      const open = el?.closest<HTMLElement>(OPEN) ?? el?.closest(ROW)?.querySelector<HTMLElement>(OPEN);
      held.current = !!open;
      if (open && open !== stop.current) roveTo(open);
    };
    roveTo(stop.current);
    // A view's effect can focus a row before these listeners attach.
    focusIsAt(document.activeElement);
    const onFocusIn = (e: FocusEvent) => focusIsAt(e.target);
    // The focus left the rows, unless it left with its row or is in the list once the task
    // ends: a browser may say that the focus left an element it is taking out, which is out
    // of the page by then, and a window that loses the focus keeps the element as the active
    // one.
    const onFocusOut = (e: FocusEvent) => {
      const from = e.target;
      const to = e.relatedTarget;
      if (!(from instanceof Node) || (to instanceof Node && list.contains(to))) return;
      queueMicrotask(() => {
        if (from.isConnected && !list.contains(document.activeElement)) held.current = false;
      });
    };
    const follow = () => {
      const was = stop.current;
      const { row, order } = place.current;
      const all = rows();
      if (!was || all.includes(was) || list.contains(row)) {
        // A control that left a row that stays took the focus off the rows with it.
        if (!list.contains(document.activeElement)) held.current = false;
        return roveTo(was);
      }
      const stays = (el: HTMLElement) => all.includes(el);
      const at = order.indexOf(was);
      const next = order.slice(at + 1).find(stays) ?? order.slice(0, at).reverse().find(stays) ?? null;
      const fell = !document.activeElement || document.activeElement === document.body;
      const hand = held.current && fell && !viewPlacesFocus;
      held.current = false;
      roveTo(next);
      if (hand) next?.focus({ preventScroll: true });
    };
    // A button clicks on Space's keyup, so both halves are taken.
    const onSpace = (e: KeyboardEvent) => {
      if (e.key !== " " || e.defaultPrevented || !(e.target instanceof Element) || !e.target.matches(OPEN)) return;
      const box = rowOf(e.target).querySelector<HTMLElement>(CHECK);
      if (!box) return;
      e.preventDefault();
      if (e.type === "keydown" && !e.repeat) box.click();
    };
    list.addEventListener("focusin", onFocusIn);
    list.addEventListener("focusout", onFocusOut);
    list.addEventListener("keydown", onSpace);
    list.addEventListener("keyup", onSpace);
    const watch = new MutationObserver(follow);
    watch.observe(list, { childList: true, subtree: true });
    return () => {
      list.removeEventListener("focusin", onFocusIn);
      list.removeEventListener("focusout", onFocusOut);
      list.removeEventListener("keydown", onSpace);
      list.removeEventListener("keyup", onSpace);
      watch.disconnect();
    };
  }, [list, roveTo, viewPlacesFocus]);

  const bindings = useMemo(() => {
    const here = (): HTMLElement | null => {
      const el = document.activeElement;
      if (el && el === detail?.current) {
        return list?.querySelector<HTMLElement>(`${OPEN}[aria-current="true"]`) ?? stop.current;
      }
      return el && list?.contains(el) ? (el.closest<HTMLElement>(ROW)?.querySelector<HTMLElement>(OPEN) ?? null) : null;
    };
    const onList = () => {
      const el = document.activeElement;
      return !el || el === document.body || el === detail?.current || !!(list && list.contains(el));
    };
    // The row scrolls into view, not its open button: the ring goes round the whole row.
    const focus = (el: HTMLElement | undefined): true => {
      if (el) rowOf(el).scrollIntoView?.({ block: "nearest" });
      el?.focus({ preventScroll: true });
      return true;
    };
    const move = (step: number): true => {
      const all = rows();
      const at = here();
      // From outside the list, the first move lands on its tab stop.
      if (!at) return focus(stop.current && all.includes(stop.current) ? stop.current : all[0]);
      return focus(all[Math.max(0, Math.min(all.length - 1, all.indexOf(at) + step))]);
    };
    const owned = () => !!document.activeElement?.closest(OWN_KEYS);
    return {
      ArrowDown: () => !owned() && onList() && move(1),
      ArrowUp: () => !owned() && onList() && move(-1),
      Home: () => !owned() && !!here() && focus(rows()[0]),
      End: () => !owned() && !!here() && focus(rows().at(-1)),
    };
  }, [detail, list, rows]);
  useKeyboard(bindings, enabled && !!list, local ? list : null);

  return setList;
}

/** A list's open buttons, each with the item key it carries in `data-key`: the `rows` a list
 *  drawn a step at a time (`useShowMore`) finds its rows with. */
export function openButtonRows(list: HTMLElement | null): Array<[string, HTMLElement]> {
  return [...(list?.querySelectorAll<HTMLElement>(OPEN) ?? [])].map((el) => [el.dataset.key ?? "", el]);
}

/** The row an open button belongs to: its `ui/ListRow`, else the button's parent. */
function rowOf(open: Element): Element {
  return open.closest(ROW) ?? open.parentElement ?? open;
}
