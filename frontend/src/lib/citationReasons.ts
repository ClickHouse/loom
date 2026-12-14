/** Why a citation's quote was not found in the revision it cites, in words, by the reason
 *  code the quote check gives. The Library's quote check keeps its own sentences, which
 *  speak about the open document. */
export const CITATION_REASON_WORDS: Record<string, string> = {
  superseded: "the document changed since",
  missing: "the document is no longer available",
  unreadable: "you cannot read the document",
  over_budget: "not checked: too many citations",
  too_large: "the document is too large to check",
  revision_not_recorded: "no revision was recorded",
  quote_too_short: "the quote is too short to check",
  partial_word: "the quote cuts a word",
  kind_not_checked: "only documents are checked",
};

/** The words for a reason code; a code this build does not know, as the server sent it. */
export const citationReason = (code: string): string =>
  Object.hasOwn(CITATION_REASON_WORDS, code) ? CITATION_REASON_WORDS[code] : code;

/** What `found` says, shown wherever a count of found citations is. */
export const FOUND_NOTE = "Found means the words are in the cited text, not that they support the claim.";
