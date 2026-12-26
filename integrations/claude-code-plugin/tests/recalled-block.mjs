// Test helpers for recalled-data blocks (lib/prompt-recall.mjs).

/** `text` with each block's id (derived from its text) removed, so text around it
 *  can be compared. */
export const noIds = (text) => String(text).replace(/ id="[0-9a-f]{16}"/g, "");

/** The keys of the memories whose lines `text` holds, in their order, without the namespace.
 *  Read from each line's brackets: a note's own words can quote another key. */
export const recalledKeys = (text) => [...text.matchAll(/^- \[memory:[^/\s\]]+\/([^\s\]]+)/gm)].map(([, key]) => key);
