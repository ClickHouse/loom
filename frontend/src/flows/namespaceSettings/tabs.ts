import type { WhoAmI } from "../../api";
import { holdsOrgAdmin } from "../../lib/namespaceUpdate";

/** The tabs a namespace's or a collection's settings open on. */
export type SettingsTab = "general" | "answers" | "governance" | "vector_search";

/** Every tab, in the order the tab bar shows them; a link's `settings_tab` names one. */
export const SETTINGS_TABS: readonly SettingsTab[] = ["general", "answers", "governance", "vector_search"];

/** Each tab's name. */
export const SETTINGS_TAB_TITLE: Record<SettingsTab, string> = {
  general: "General",
  answers: "Answers",
  governance: "Governance",
  vector_search: "Vector search",
};

/** What the settings are of: a namespace, or a collection under its `col-` namespace. */
export type SettingsSubject =
  | { kind: "namespace"; org: string; namespace: string }
  | { kind: "collection"; org: string; collection: string; address: string };

/** The tabs the subject's settings show this caller: every tab for one who manages it, a
 *  repository's namespace included; none below that, where the settings are one pane. */
export function tabsShown(_subject: SettingsSubject, canManage: boolean): SettingsTab[] {
  return canManage ? [...SETTINGS_TABS] : [];
}

/** Below admin: the sections shown read-only, stacked under one another with no tab bar.
 *  General holds the fields, locked; Vector search each class's methods and the state of
 *  each scope's index, with no change control. */
export function readOnlySections(_subject: SettingsSubject, canManage: boolean): SettingsTab[] {
  return canManage ? [] : ["general", "vector_search"];
}

/** Whether the fields only an org admin sets show. The server takes them only from an org
 *  admin's own token of the subject's org `org` (`label_settings._require_org_admin`), so
 *  they show for that token (`holdsOrgAdmin`) and with sign-in off, where the server checks
 *  no caller. The tabs render only for the subject's admins (`tabsShown`), so on a collection
 *  this is a collection admin who is also an org admin. */
export function orgAdminFieldsShown(whoami: WhoAmI | null, org: string): boolean {
  return (!!whoami && !whoami.authenticated) || holdsOrgAdmin(whoami, org);
}

/** Whether the server returned `field`: a server a release behind omits a field it does
 *  not serve, and its control is read-only. */
export const fieldServed = <T extends object>(info: T | null, field: keyof T): boolean => !!info && field in info;

/** Why a control of a field the server did not return is read-only. */
export const NOT_SERVED = "This server does not serve this setting yet.";

/** What a tab no setting fills yet says. */
export const NOTHING_TO_SET = "Nothing to set here yet.";

/** What the Governance tab of a repository's namespace says in place of the rows: what a
 *  namespace's tab holds, and why a namespace that holds a code index shows none of it.
 *  The rows it names are those `SETTING_FIELDS` (`fields.ts`) gives a namespace's tab. */
export const REPOSITORY_GOVERNANCE =
  "On a namespace, Governance holds the attribution opt-out, the labelling of people's writes, the decision categories and the labels. This namespace holds a repository's code index, so none of them is set here.";
