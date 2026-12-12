// Whether conversation recording is on for a namespace.
//
// The owner's Record conversations switch on the dashboard's Conversations page
// (`conversation_logging_enabled`) is the only thing that decides whether turns
// are kept. The server accepts an append into a namespace with the switch off
// and stores nothing (`stored: false, reason: "logging_disabled"`), so a client
// that ignored the reply would send every turn for nothing and its primer would
// claim logging it does not do. This module keeps what the server said, per
// server + org + namespace, in a small tmp file:
//
//   - the flusher records each append batch's verdict;
//   - the conversation hook skips appends while a fresh "off" is cached,
//     re-asking once the cache is older than RECORDING_TTL_MS, so the
//     owner turning it back on is picked up;
//   - the SessionStart primer states the truth, from the cache or one
//     `namespace.get`, and its notices read the same answer: whether the
//     session's token owns the namespace (`namespaceStateFrom`).
//
// Pure helpers plus two tiny file reads/writes; every failure reads as
// "unknown", and unknown sends the turns.

import os from "node:os";
import { readJsonFile, tmpStatePath, writeJsonFile } from "./tmp-state.mjs";

export const RECORDING_TTL_MS = 10 * 60 * 1000;

/** The cache file for one (server, org, namespace). */
export function recordingCachePath(serverUrl, org, namespace, tmp = os.tmpdir()) {
  return tmpStatePath("recording", `${serverUrl || ""}|${org || ""}|${namespace || ""}`, { tmp });
}

/** true / false from a cache younger than `ttlMs`; null when unknown. */
export function readRecording(serverUrl, org, namespace, { now = Date.now(), ttlMs = RECORDING_TTL_MS, tmp } = {}) {
  const c = readJsonFile(recordingCachePath(serverUrl, org, namespace, tmp), null);
  if (!c || typeof c.on !== "boolean" || !(now - Number(c.ts) < ttlMs)) return null;
  return c.on;
}

/** Cache the switch, and with it what `namespace.get` said of ownership
 *  (`namespaceStateFrom`). The flusher knows only the switch, and its entry
 *  leaves `own_known` false. */
export function writeRecording(
  serverUrl,
  org,
  namespace,
  on,
  { own = false, ownKnown = false, ownWithPersonalToken = false, now = Date.now(), tmp } = {},
) {
  if (typeof on !== "boolean") return;
  writeJsonFile(recordingCachePath(serverUrl, org, namespace, tmp), {
    ts: now,
    on,
    own,
    own_known: ownKnown,
    own_with_personal_token: ownWithPersonalToken,
  });
}

/** The namespace state of a cache younger than `ttlMs`, or null. Only an
 *  entry written from `namespace.get` answers: one the flusher rewrote with
 *  the switch alone would hide the ownership every notice reads. */
export function readNamespaceState(
  serverUrl,
  org,
  namespace,
  { now = Date.now(), ttlMs = RECORDING_TTL_MS, tmp } = {},
) {
  const c = readJsonFile(recordingCachePath(serverUrl, org, namespace, tmp), null);
  if (!c || c.own_known !== true || typeof c.on !== "boolean" || !(now - Number(c.ts) < ttlMs)) return null;
  return { on: c.on, own: c.own === true, ownKnown: true, ownWithPersonalToken: c.own_with_personal_token === true };
}

/** What a batch of `conversation.append` replies says about the switch:
 *  false when the server refused to keep a turn because recording is off,
 *  true when it kept one, null when the replies say neither (failures). */
export function recordingFromAppends(replies) {
  let on = null;
  for (const r of replies || []) {
    if (!r || typeof r !== "object") continue;
    if (r.stored === false && r.reason === "logging_disabled") return false;
    if (r.stored === true) on = true;
  }
  return on;
}

/** The switch from a `namespace.get` reply, or null. */
export function recordingFromNamespace(body) {
  if (!body || body.found !== true) return null;
  const v = body.conversation_logging_enabled;
  return typeof v === "boolean" ? v : null;
}

/** What a `namespace.get` reply says for this session, or null without one:
 *  `on`, the switch (null when unknown); `own`, whether the token's person
 *  owns the namespace; `ownKnown`, whether the server said (an older one
 *  answers no `own`, and no notice that reads it shows);
 *  `ownWithPersonalToken`, whether a personal token would own it where this
 *  token, which writes as itself, does not. */
export function namespaceStateFrom(body) {
  if (!body || body.found !== true) return null;
  return {
    on: recordingFromNamespace(body),
    own: body.own === true,
    ownKnown: typeof body.own === "boolean",
    ownWithPersonalToken: body.own_with_personal_token === true,
  };
}

/** The session-start notices a namespace state calls for (lib/attention.mjs
 *  `Notice`). A token that writes as itself in its creator's own namespace,
 *  with recording off, finds only the sessions it wrote there: it is told
 *  once how to find all of the person's. With recording on it reads every
 *  session, and the notice would be false. */
export function namespaceNotices(state, { namespace }) {
  const notices = [];
  if (state?.ownKnown && !state.own && state.ownWithPersonalToken && state.on === false) {
    notices.push({
      priority: 2,
      key: "personal-token",
      once: true,
      version: 1,
      text:
        `Loom: this token writes as itself, so in ${namespace} it finds only the ` +
        'sessions it wrote. Create a "My coding agent" token (Settings → Tokens) ' +
        "and use it here to find all of yours.",
    });
  }
  return notices;
}

/** The primer's conversation line for a known or unknown switch. */
export function recordingPrimerLine(on, namespace) {
  const dont = "Do NOT call loom_conversation_create / loom_conversation_append yourself";
  if (on === false) {
    return (
      `# Loom: conversation recording is off for ${namespace} ` +
      "(the owner's Record conversations switch on the dashboard's Conversations page); " +
      `turns are not kept. ${dont}: they would not be stored either.`
    );
  }
  if (on === true) {
    return (
      "# Loom: conversation logging is automatic (handled by the Stop hook). " +
      `${dont} — doing so would duplicate every turn.`
    );
  }
  return (
    `# Loom: the Stop hook records this conversation when recording is on for ${namespace} ` +
    `(the owner's Record conversations switch on the dashboard's Conversations page). ${dont}.`
  );
}
