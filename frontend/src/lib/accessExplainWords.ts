// The words of a source's Explain access: its fields, its answer and the reason codes the
// server answers with.

/** One plain sentence per reason code the server answers, in the order it lists them, none
 *  naming an item. tests/unit/test_library_sources_words.py holds the keys equal to the
 *  server's codes. Keep each entry's key on its own line, at two spaces. */
export const ACCESS_CODE_WORDS: Record<string, string> = {
  item_not_found: "The namespace holds no such item, or it is one you may not explain.",
  namespace_grant: "A grant lets the person read the namespace, or it is their personal namespace.",
  org_admin: "The person holds no grant but is an org admin, who reads this namespace.",
  platform_admin: "The person holds no grant but is a platform admin, who reads this namespace.",
  no_namespace_grant: "Neither a grant nor an admin role lets the person read the namespace.",
  not_a_person: "This is a bot, an agent or a group: an access list admits one only when it admits anyone.",
  identity_ambiguous: "The address belongs to more than one account, so nothing was judged for it.",
  no_verified_email: "The person has no verified email, so no email, domain or group entry can match.",
  copy_withheld:
    "Reads leave the item out: its source was not verified recently, switched to provider permissions, is set to withhold and past its deletion bound, is past the deadline for an acknowledgement or a declaration of its upstream's rights that it lacks, or this deployment stops its copies: sign-in is off, or an operator turned connected and crawl sources off.",
  list_unread: "A copy has no current access list, so nobody reads it.",
  list_stale: "A copy's access list, or its source's listing, is older than the source allows.",
  not_presenting: "The person does not present their own account to the observed source that holds a copy.",
  listing_in_progress: "The person presented to the observed source, and their first listing has not finished yet.",
  listing_stale:
    "The person's last complete listing of the observed source is older than the source allows, or it failed.",
  single_presenter_not_opted_in:
    "The source stores no copy: only the person's own listing holds the item, and they did not opt in to storing items only they can open.",
  anyone: "A copy's access list admits anyone.",
  listed_owner: "The person owns a copy.",
  listed_email: "A verified email of the person is on a copy's access list.",
  listed_domain: "The person's verified domain is on a copy's access list.",
  listed_group: "The person is in a group on a copy's access list, its members read recently enough.",
  membership_stale: "A group on a copy's access list holds the person, but its members were read too long ago.",
  group_cap_exceeded: "A listed group holds the person, but they are in more of the source's groups than allowed.",
  group_cap_unknown: "A listed group holds the person, but how many of the source's groups they are in is not known.",
  not_listed: "No entry of a copy's access list names the person, or the copy is kept for its owner alone.",
  not_discoverable: "A copy's access list admits the person, but search and listing leave it out for them.",
  audience_no_namespace_grant: "The group audience has no grant on this namespace, so a read under it leaves it out.",
  audience_unbound: "No binding of the source names this bot and this group audience.",
  audience_too_large: "The group has more members than a binding admits.",
  audience_too_small: "The group has fewer members than a binding admits.",
  audience_stale: "The group's members were not read recently enough.",
  conversation_unverified:
    "A binding's conversation has no member list, synced recently enough, that identifies every member, and its host does not enforce the group.",
  conversation_member_outside_group: "A binding's conversation has a member who is not in the group.",
  accountable_person_inactive: "A binding's accountable person is no longer an active person of the org.",
  audience_member_not_listed: "A copy's access list leaves out a member of the group, or a member does not present it.",
  accountable_person_not_listed:
    "A copy's access list leaves out a binding's accountable person, or they do not present it.",
};

export const UNKNOWN_CODE = "This dashboard has no description for this code yet.";

/** The sentence for `code`, or `UNKNOWN_CODE` for one a newer server answers. */
export function accessCodeWords(code: string): string {
  return Object.hasOwn(ACCESS_CODE_WORDS, code) ? ACCESS_CODE_WORDS[code] : UNKNOWN_CODE;
}

export const EXPLAIN_HEADING = "Explain access";
export const EXPLAIN = "Explain";
export const ITEM_LABEL = "Item";
export const ITEM_HINT = "Its address as its source names it";
export const PRINCIPAL_LABEL = "Person";
export const PRINCIPAL_HINT = "An email or a sign-in subject; with an audience, the bot as sa:<bot>";
export const AUDIENCE_LABEL = "Audience";
export const AUDIENCE_HINT = "Optional: a group audience, group:<id>, the bot reads under";
export const FILL_BOTH = "Enter an item and a person.";
export const ASKING = "Explaining access";
/** Echoes what was typed, never words of the answer. */
export const RESULT_FOR = (principal: string, item: string) => `For ${principal} on ${item}`;
export const READS = "Can read";
export const DOES_NOT_READ = "Cannot read";
export const REASONS = "Reasons";
export const CODES_ONLY_NOTE = "Explain access answers with reason codes only, never the item's title or text.";
export const NOT_SERVED_LINE = "This server does not explain access yet. Try again after the upgrade.";
