/**
 * The fields of each native source kind, in one module per kind. Add a source draws a
 * kind's items and options from here, and Edit items draws the controls they share (a
 * repository's pull requests, the follow and propose switches, a team's data sets, a
 * workspace's exclusions) from the same modules, so the two forms cannot drift apart.
 */
import type { ReactNode } from "react";
import type { SetField, SourceForm } from "../../lib/knowledgeSources";
import { GithubItemsFields, GithubOptionsFields } from "./github";
import { LinearItemsFields, LinearOptionsFields } from "./linear";
import { NotionItemsFields } from "./notion";
import { SlackItemsFields, SlackOptionsFields } from "./slack";

/** The source kinds whose items and options Loom reads with its own client. */
export type NativeKind = "github" | "notion" | "slack" | "linear";

export const NATIVE_KINDS: readonly NativeKind[] = ["github", "notion", "slack", "linear"];

export interface KindFieldsProps {
  form: SourceForm;
  set: SetField;
  /** The namespace is restricted: a tracker source may read customer requests. */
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
  return (NATIVE_KINDS as readonly string[]).includes(kind) ? KIND_FIELDS[kind as NativeKind] : null;
}
