import { within } from "./rtl";

/** The state Click UI's class names the badge that draws `text` inside `container` with:
 *  `danger`, `warning`, `neutral` and so on; "" when the text sits in no badge. */
export function badgeState(container: HTMLElement, text: string): string {
  const badge = within(container).getByText(text).closest("[class*='typestate']");
  return /typestate_[a-z]+-([a-z]+)/.exec(badge?.className ?? "")?.[1] ?? "";
}
