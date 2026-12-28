import { vi } from "vitest";
import { PHONE_QUERY } from "../lib/useMedia";
import { act } from "./rtl";

/** Change the phone breakpoint in place, as zooming or resizing does. */
export function phoneLayout(initial = true) {
  const phone = Object.assign(new EventTarget(), { matches: initial });
  vi.stubGlobal("matchMedia", (query: string) =>
    query === PHONE_QUERY ? phone : Object.assign(new EventTarget(), { matches: false }),
  );
  return (matches: boolean) =>
    act(() => {
      phone.matches = matches;
      phone.dispatchEvent(new Event("change"));
    });
}
