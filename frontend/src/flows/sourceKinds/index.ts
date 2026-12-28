/**
 * The fields of each native source kind, in one module per kind. Add a source draws a
 * kind's items and options from here. Edit items draws every field the two forms share (the
 * pull requests and filters of the repositories it adds, the follow and propose switches, a
 * team's data sets and archived issues, the exclusions a workspace adds) from the same
 * modules, so a shared field cannot drift between them; the rest of Edit items is its own:
 * the held items it lists with their own controls, and the repositories and links it adds.
 */
import type { ReactNode } from "react";
import type { PlaceNoun, SetField, SourceForm } from "../../lib/knowledgeSources";
import { GithubItemsFields, GithubOptionsFields } from "./github";
import { LinearItemsFields, LinearOptionsFields } from "./linear";
import { NotionItemsFields } from "./notion";
import { SlackItemsFields, SlackOptionsFields } from "./slack";

/** The source kinds whose items and options Loom reads with its own client. */
export type NativeKind = "github" | "notion" | "slack" | "linear";

export interface KindFieldsProps {
  form: SourceForm;
  set: SetField;
  /** What the form calls the place the source goes to. */
  noun: PlaceNoun;
  /** The place is restricted: a tracker source may read customer requests. */
  restricted: boolean;
  /** The deployment lets a tracker source keep its private teams for each team's members. */
  teamMembers: boolean;
  /** Opens a second Add a source for the customer requests this place does not read; absent
   *  where none can be opened. */
  onRouteCustomerRequests?: () => void;
}

export interface KindFields {
  /** What the source reads: its repositories, pages, channels or teams. */
  ItemsFields: (props: KindFieldsProps) => ReactNode;
  /** The options its items take, after them; null for a kind that takes none here. */
  OptionsFields: ((props: KindFieldsProps) => ReactNode) | null;
}

export const KIND_FIELDS: Readonly<Record<NativeKind, KindFields>> = {
  github: { ItemsFields: GithubItemsFields, OptionsFields: GithubOptionsFields },
  notion: { ItemsFields: NotionItemsFields, OptionsFields: null },
  slack: { ItemsFields: SlackItemsFields, OptionsFields: SlackOptionsFields },
  linear: { ItemsFields: LinearItemsFields, OptionsFields: LinearOptionsFields },
};

/** The fields of `kind`; null for a kind that is not native. */
export function kindFieldsFor(kind: string): KindFields | null {
  return Object.hasOwn(KIND_FIELDS, kind) ? KIND_FIELDS[kind as NativeKind] : null;
}
