// The words of a grant to `public`, wherever the dashboard offers or shows one: a
// collection's Share dialog and a repository's audience grants. A public grant is "readable
// outside the org"; a link-shared item is another thing, and none of these words names a link.

/** The subject a public grant names, as the server spells it in a collection's grants and a
 *  repository's audience grants. */
export const PUBLIC_SUBJECT = "public";
/** A public grant as a members list, the sharing header and an audience grants list name it. */
export const PUBLIC_LABEL = "Public: readable outside the org";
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
