// The Library's filters as a wider page draws them: one Filters menu at the end of the toolbar.
import userEvent from "@testing-library/user-event";
import { screen, within } from "./rtl";

/** Opens the Filters menu and answers its choice `name`. */
export async function filterChoice(name: string): Promise<HTMLElement> {
  await userEvent.click(screen.getByRole("button", { name: /^Filters(, some in force)?$/ }));
  return within(await screen.findByRole("menu", { name: "Filters" })).getByRole("menuitemcheckbox", { name });
}

/** Whether the Filters button says a filter is in force. */
export const inForce = (): boolean => !!screen.queryByRole("button", { name: "Filters, some in force" });
