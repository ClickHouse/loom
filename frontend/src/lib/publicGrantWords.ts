// The words of a grant to `public`, wherever the dashboard offers or shows one: a
// collection's Share dialog and a repository's audience grants. A public grant is "readable
// outside the org"; a link-shared item is another thing, and none of these words names a link.
import { fmtCount } from "./format";

/** The subject a public grant names, as the server spells it in a collection's grants and a
 *  repository's audience grants. */
export const PUBLIC_SUBJECT = "public";
/** A public grant as a members list, the sharing header and an audience grants list name it once
 *  the org's switch was read on. */
export const PUBLIC_LABEL = "Public: readable outside the org";
/** A public grant in a members list or an audience grants list unless the org's switch was read
 *  on, and in a collection's sharing header while it was not read: the caller is no org admin,
 *  who is not told the switch, or the read is out or failed. */
export const PUBLIC_LABEL_IF_ON = `${PUBLIC_LABEL} while the org's public grants are on`;
/** A public grant's name: `PUBLIC_LABEL` only once the org's switch was read on. */
export function publicLabel(switchOn: boolean): string {
  return switchOn ? PUBLIC_LABEL : PUBLIC_LABEL_IF_ON;
}
/** The control that adds a public grant: a dry run, then its confirm. */
export const PUBLIC_GRANT_ACTION = "Grant readable outside the org…";
/** The dry run's confirm step. */
export const PUBLIC_DRY_RUN_TITLE = "Make this readable outside the org?";
/** Why a restricted place offers no public grant: the server refuses it there. */
export const PUBLIC_RESTRICTED_REASON = "Restricted content cannot be readable outside the org.";
/** A public grant's confirm refused because what it rests on changed since its dry run. */
export const PUBLIC_CHANGED_LINE = "Access changed since the dry run. Run it again.";
/** Why a field that names a subject or a group takes no `public`: that grant has a dry run of
 *  its own, behind `PUBLIC_GRANT_ACTION`. */
export const PUBLIC_TYPED = `To make it readable outside the org, use ${PUBLIC_GRANT_ACTION}`;
/** Why the Share dialog offers no public grant while the org's switch is off, and what typing
 *  `public` there answers: the server refuses the grant (`public_grants_off`) until an org admin
 *  turns public grants on. */
export const PUBLIC_OFF_TYPED = "Public grants are off for this org. An org admin turns them on in Guardrails.";
/** Under a stored public grant in a members list while the org's switch is off. */
export const PUBLIC_OFF_ROW = "Serves nothing while the org's public grants are off.";
/** In a collection's sharing header while its public grant is stored and the switch is off. */
export const PUBLIC_OFF_HEADER = "Its grant readable outside the org serves nothing while public grants are off";
/** What typing `public` answers when the dashboard could not read the org's switch. */
export const PUBLIC_SWITCH_UNREAD = "Whether public grants are on for this org could not be read. Try again.";
/** Why an org admin on a scoped or delegated token cannot turn the switch on: turning it on
 *  takes the org-wide view a public grant takes (`authz.org_wide_admin`). */
export const PUBLIC_SWITCH_ON_REASON =
  "Only an org admin signed in with their own account, or a platform admin, can turn public grants on.";
/** The org switch on the Guardrails page (`org.set_public_grants`). */
export const PUBLIC_SWITCH_LABEL = "Public grants";
/** In both of the switch's confirmations: turning it either way decides again the removal entries
 *  that rest on what the public reads (a `public` entry lapses once its place is no longer granted
 *  to the public, an `everyone` or `org_readable` one once the public reaches the target). */
export const PUBLIC_SWITCH_REMOVALS =
  "Labels whose removal depends on what the public reads may apply again, hiding some rows written from other places from readers who do not hold those places until this is turned back.";
/** Under the switch when the org holds no grant to `public`. */
export const PUBLIC_NONE_HELD = "No collection or repository holds a public grant.";
/** Under the switch when the collections or repositories holding one could not be counted. */
export const PUBLIC_COUNTS_UNREAD = "How many collections and repositories hold a public grant could not be read.";

/** "3 collections and 1 repository": how many hold a public grant, by kind; null when either
 *  count was not read. */
export function publicHeldWords(collections: number | null, repositories: number | null): string | null {
  if (collections === null || repositories === null) return null;
  return `${fmtCount(collections, "collection")} and ${fmtCount(repositories, "repository", "repositories")}`;
}
