// What a connected source leaves to a shared source of the same workspace, and what two
// registrations of one upstream hold in common, as knowledge.source.inspect, add and
// connection.list answer them.
import { fmtInt } from "./format";

/** Another active registration of the same upstream, in a place the caller reads. */
export interface KnowledgeSourceRegistration {
  namespace: string;
  name: string;
}

/** Something an add stored the source despite: `already_registered` when an active
 *  registration of the same upstream exists in the org, naming only those in places the
 *  caller reads; `hidden` counts the rest. A later server may send another code. */
export interface KnowledgeSourceWarning {
  code: string;
  message: string;
  registrations: KnowledgeSourceRegistration[];
  hidden?: number;
}

/** The items a source and another registration of its upstream both hold, as the
 *  source's last pass counted them; `namespace` and `name` are "" for a registration in a
 *  place the caller does not read. */
export interface KnowledgeSourceOverlap {
  namespace: string;
  name: string;
  items: number;
}

/** The warning code of an add whose upstream another source already reads. */
export const ALREADY_REGISTERED = "already_registered";

/** The add form's field for why a source is kept beside another registration. */
export const DUPLICATE_REASON_LABEL = "Reason for keeping both";
export const DUPLICATE_REASON_CHARS = 200;
export const DUPLICATE_REASON_HINT =
  "Optional. Say why this source is needed beside the other, such as another permission path or a part of its readers. It is shown with the source.";

/** The Coverage section's label of a connected source's covered items. */
export const COVERED_LABEL = "Covered";

/** A connected source's covered items in words: those its last complete pass did not store
 *  because a shared source of the same workspace holds them and lets the owner read them
 *  there. */
export function coveredWords(n: number): string {
  return `${fmtInt(n)} ${n === 1 ? "item" : "items"} readable through a shared source of the same workspace, not stored again`;
}

/** How a registration in a place the caller does not read is named. */
export const HIDDEN_REGISTRATION = "another registration (an org admin can see where)";

/** One overlap in words: the other registration and the items both hold. */
export function overlapLine(o: KnowledgeSourceOverlap): string {
  const who = o.namespace ? `${o.namespace}/${o.name}` : HIDDEN_REGISTRATION;
  return `${who}: ${fmtInt(o.items)} ${o.items === 1 ? "item" : "items"} in common`;
}

/** The add answer's warnings this dashboard shows: an `already_registered` one, the only
 *  code it knows; [] for none and from an older server. */
export function registeredWarnings(warnings: KnowledgeSourceWarning[] | undefined): KnowledgeSourceWarning[] {
  return (warnings ?? []).filter((w) => w.code === ALREADY_REGISTERED && typeof w.message === "string");
}
