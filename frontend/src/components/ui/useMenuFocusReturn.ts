import { useRef, type FocusEvent } from "react";
import { focusGivenBack } from "../../lib/place";

/** Returning focus from a menu or a dialog it opened should leave the trigger's tooltip closed. */
export function useMenuFocusReturn() {
  const givingBack = useRef(false);
  return {
    onTriggerFocus(event: FocusEvent<HTMLButtonElement>) {
      if (givingBack.current || focusGivenBack()) event.preventDefault();
    },
    onCloseAutoFocus() {
      // Radix focuses the trigger synchronously unless the person clicked outside.
      givingBack.current = true;
      queueMicrotask(() => {
        givingBack.current = false;
      });
    },
  };
}
