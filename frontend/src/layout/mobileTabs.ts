import type { View } from "../lib/state";

/** The bottom nav's page tabs; every other page is in its "More" sheet. */
export const PRIMARY_IDS: View[] = ["memories", "knowledge", "runs"];

export const isPrimaryTab = (m: { id: View }): boolean => PRIMARY_IDS.includes(m.id);

/** The current tab and sheet entry use the rail's selected fill. */
export const ACTIVE = "workspace-nav-current";

/** The tab a view counts under: the Memories section's other routes are Memories. */
export function primaryView(view: View): View {
  return view === "clean-up" || view === "recall" || view === "copy-rules" ? "memories" : view;
}
