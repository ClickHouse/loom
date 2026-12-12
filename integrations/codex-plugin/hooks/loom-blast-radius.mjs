#!/usr/bin/env node
// loom-blast-radius — PostToolUse (Edit|Write|MultiEdit).
//
// After the agent edits a file in a loom-indexed repository, diff that file
// against HEAD, ask `code.impact` (diff shape, depth 1) what the touched
// symbols reach, and inject ONE line: callers, tests reaching the change, and
// the co-change partners this session has not touched. The line lands while
// the agent is still in the edit, which is when a missed sibling file is
// cheap to fix.
//
// The test gate's edit-time line rides the same context: the first edit of a
// file this session also asks `code.test_gate` for the file's tests and, when
// one of them is the file's own test with a runner the checkout configures,
// names its command (lib/test-gate.mjs), in place of the radius's own count
// of tests. This script is the only one run after an edit tool, so an edit
// gets one line.
// LOOM_TEST_GATE=block or off leaves the radius alone.
//
// Fail-open everywhere: no token, not an indexed repo, untracked file, empty
// diff, server slow → nothing is printed. Each request is bounded (3 s) and
// the two go out together. The same touched-symbol set for a file is reported
// once per session.
//
//   LOOM_BLAST_RADIUS=off        disable the radius; the test line stays
//   LOOM_BLAST_MAX_NAMES=5       callers named inline
//   LOOM_BLAST_DEPTH=1           impact depth (1 or 2)
//   LOOM_BLAST_PER_HOP=50        impacted rows requested per hop (counts stay exact)

import fs from "node:fs";
import path from "node:path";
import {
  gateAdvises,
  git,
  gitToplevel,
  planeEnabled,
  postBounded,
  readStdinJson,
  DIFF_ARGS,
  diffHeaders,
  resolveServerUrl,
  resolveToken,
  runHookMain,
  scheduleExit,
  envSwitch,
} from "../lib/loom-client.mjs";
import { relativeForLookup, targetPath } from "../lib/file-context.mjs";
import { resolveIndexedRepo } from "../lib/repo-scope.mjs";
import { readSessionState, writeSessionState } from "../lib/tmp-state.mjs";
import { blastPayload, blastSignature, decideEmit, impactBody, renderBlast } from "../lib/blast-radius.mjs";
import { offView } from "../lib/session-switches.mjs";
import { adviceFiles, adviceLines } from "../lib/test-gate.mjs";

const CODE = planeEnabled("code");
const ENABLED = CODE && envSwitch("LOOM_BLAST_RADIUS", true);
const ADVISE = CODE && gateAdvises();
const MAX_NAMES = Number(process.env.LOOM_BLAST_MAX_NAMES || 5);
const DEPTH = Math.min(2, Math.max(1, Number(process.env.LOOM_BLAST_DEPTH || 1)));
const PER_HOP = Math.min(500, Math.max(1, Number(process.env.LOOM_BLAST_PER_HOP || 50)));
const TOOLS = new Set(["Edit", "Write", "MultiEdit", "apply_patch"]);

async function main() {
  if (!ENABLED && !ADVISE) {
    scheduleExit(0);
    return;
  }
  const token = resolveToken();
  if (!token) {
    scheduleExit(0);
    return;
  }

  const payload = await readStdinJson();
  // Off the record: no lookup (Codex starts this hook itself).
  if (!TOOLS.has(String(payload.tool_name || "")) || offView(payload).off) {
    scheduleExit(0);
    return;
  }
  const file = targetPath(payload.tool_name, payload.tool_input);
  if (!file) {
    scheduleExit(0);
    return;
  }

  const cwd = payload.cwd || process.cwd();
  const root = gitToplevel(cwd);
  if (!root) {
    scheduleExit(0);
    return;
  }
  const rel = relativeForLookup(root, file, cwd);
  if (!rel || (rel === path.basename(file) && !fs.existsSync(path.join(root, rel)))) {
    scheduleExit(0);
    return;
  }

  const repo = await resolveIndexedRepo(root, { consumer: "claude-code-blast" });
  if (!repo.indexed) {
    scheduleExit(0);
    return;
  }

  // The session's edits to this file, as the index will see them: post-image
  // line numbers, no context lines to subtract. Untracked = nothing depends
  // on it yet; empty = the edit was a no-op or already committed. The outline is
  // sent in its place; with no `+++` path in it (a mode-only change, a binary file,
  // a header dropped for a line end) the server has nothing to read.
  const diff = ENABLED
    ? git(["diff", ...DIFF_ARGS, "--unified=0", "HEAD", "--", rel], root, { timeoutMs: 2000, raw: true })
    : "";
  const outline = diffHeaders(diff, 200_000);
  const files = ADVISE ? adviceFiles(payload, { root, cwd }).files : [];
  const [impact, advice] = await Promise.all([
    /^\+\+\+ /m.test(outline)
      ? postBounded("code.impact", impactBody(repo, outline, { depth: DEPTH, perHop: PER_HOP }), {
          token,
          serverUrl: resolveServerUrl(),
        })
      : null,
    files.length ? adviceLines(payload, files, { root, repo, token }) : [],
  ]);

  let blast = "";
  if (impact) {
    const touchedPaths = git(["diff", "--name-only", "HEAD"], root, { timeoutMs: 2000 })
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    const decision = decideEmit(readSessionState("blast", payload.session_id), rel, blastSignature(rel, impact));
    writeSessionState("blast", payload.session_id, decision.cache);
    // A test line for this file names a command, so the radius does not count tests too.
    const named = advice.some((a) => a.rel === rel);
    if (decision.emit) blast = renderBlast(rel, impact, { maxNames: MAX_NAMES, touchedPaths, tests: !named });
  }
  const text = [blast, advice.map((a) => a.text).join("\n")].filter(Boolean).join(" ");
  scheduleExit(0);
  return text ? blastPayload(text) : undefined;
}

runHookMain(main);
