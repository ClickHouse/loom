// What a session's usage rows and its run say of its automatic recall: the plugin's
// version, the recall's mode and the session's arm. In the holdout arm the session gets no
// memory by itself (lib/recall-gate.mjs) and still reports, so the two arms can be compared.
//
// Imports nothing that reads a run: lib/run-hook.mjs, which the gate reads, imports this file.

import { createHash } from "node:crypto";
import { envNumber, planeEnabled, promptRecallMode } from "./loom-client.mjs";
import { pluginVersion } from "./server-version.mjs";

/** The percent of sessions in the holdout: LOOM_RECALL_HOLDOUT, 0 to 100; 0 when it is
 *  unset or no number. */
export function holdoutShare(env = process.env) {
  return envNumber("LOOM_RECALL_HOLDOUT", 0, { min: 0, max: 100, env });
}

/** The session's arm, `on` or `holdout`: a hash of its id places it between 0.00 and 99.99,
 *  and it is held out below the share. So every process of the session agrees, and a larger
 *  share keeps every session of a smaller one. `on` without an id. */
export function recallArm(env, sessionId) {
  if (!sessionId) return "on";
  const place = (createHash("sha256").update(String(sessionId)).digest().readUInt32BE() % 10_000) / 100;
  return place < holdoutShare(env) ? "holdout" : "on";
}

/** The labels of the session's usage rows and run. `recall_mode` is `off` also where the
 *  install runs no memory. */
export function recallLabels(env, sessionId) {
  return {
    plugin_version: pluginVersion(),
    recall_mode: planeEnabled("memory", env) ? promptRecallMode(env) : "off",
    recall_arm: recallArm(env, sessionId),
  };
}

/** What a session in the holdout is told at its start. */
export function holdoutLine(env = process.env) {
  return (
    `Loom: this session gets no recalled memory (holdout, LOOM_RECALL_HOLDOUT=${holdoutShare(env)}). ` +
    "Loom tools still answer."
  );
}
