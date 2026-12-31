// What the decision sample's pages call its origins and say on a server without its
// operations. Shared by Sample mode, Decision labelling, the report and Health's Decision
// quality card, so a page that shows only a report loads none of the others.
import type { StratumOrigin } from "../api/decisionStrata";

/** What Sample mode and the Decision quality card say on a server without the ops. */
export const SAMPLES_ABSENT = "This server does not have decision samples yet.";
/** What Decision labelling says on a server without the ops. */
export const LABELLING_ABSENT = "This server does not have decision labelling yet.";

/** Each origin's name in a heading or a row. */
export const ORIGIN_NAMES: Record<StratumOrigin, string> = {
  meeting: "Meetings",
  chat: "Chat",
  email: "Email",
  issue: "Issues",
  document: "Documents",
};

/** An origin's name; an origin a later server adds reads as it is served. */
export const originName = (origin: string): string => ORIGIN_NAMES[origin as StratumOrigin] ?? origin;
