import { useEffect, useRef } from "react";
import { focusViewHeading } from "./place";

/** The Library tree's landmark name, which the focus handoff finds it by. */
export const LIBRARY_PLACES_LABEL = "Document places";

/** The place picker's name, shown where no tree is: the page hands it the focus when the tree goes. */
export const PLACE_PICKER_LABEL = "Show the documents of";

/** Where the focus goes: the tree's current row (else its first) when it is drawn, the place
 *  picker when it goes. */
function handoffTarget(besideTree: boolean): HTMLElement | null {
  if (!besideTree) return document.querySelector<HTMLElement>(`[aria-label="${PLACE_PICKER_LABEL}"]`);
  const tree = document.querySelector(`nav[aria-label="${LIBRARY_PLACES_LABEL}"]`);
  return tree?.querySelector<HTMLElement>('a[aria-current="page"]') ?? tree?.querySelector<HTMLElement>("a") ?? null;
}

/** A layout change can remove the focused control. Return focus to the place shown
 *  once the tree or picker has rendered. A background click fires no focusin, so the
 *  last control inside main still counts after that click. */
export function useTreeFocusHandoff(besideTree: boolean, phone: boolean): void {
  const last = useRef<Element | null>(null);
  useEffect(() => {
    const onFocusIn = (e: FocusEvent) => {
      // A popper (the picker's list and its search) is portalled out of <main> but belongs to
      // the control that opened it: that control stays the one to hand on.
      if (e.target instanceof Element && e.target.closest("[data-radix-popper-content-wrapper]")) return;
      // Focus that leaves <main> otherwise (a dialog, the header) is not this hook's to hand back.
      last.current = e.target instanceof Element && e.target.closest("#main") ? e.target : null;
    };
    document.addEventListener("focusin", onFocusIn);
    return () => document.removeEventListener("focusin", onFocusIn);
  }, []);
  const seen = useRef({ besideTree, phone });
  useEffect(() => {
    if (seen.current.besideTree === besideTree && seen.current.phone === phone) return;
    seen.current = { besideTree, phone };
    const frame = requestAnimationFrame(() => {
      const active = document.activeElement;
      if ((active && active !== document.body) || !last.current || last.current.isConnected) return;
      const to = handoffTarget(besideTree);
      if (to) to.focus();
      else focusViewHeading();
    });
    return () => cancelAnimationFrame(frame);
  }, [besideTree, phone]);
}
