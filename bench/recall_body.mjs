// Asks and prints what the Claude Code plugin's prompt hook (loom-prompt-recall) would for the
// first prompt of a session, with the plugin's own functions and its default settings, so the
// noise benchmark (bench/memory_degradation.py) reads memory as a session does.
//
//   node bench/recall_body.mjs body    {"org", "namespace", "agent", "remote", "session_id", "prompt"}
//                                      -> {"body", "headers"}, the hook's context.pack request
//   node bench/recall_body.mjs render  the answer of context.pack
//                                      -> {"text", "cites", "records"}, what the hook prints
//                                         of it: the text, and each record's citation and line
//
// JSON lines on stdin, one JSON line out for each. `remote` is the checkout's git remote. The
// request leaves out `exclude_keys`: it names the repository's command rows, which a
// benchmark's namespace does not hold.

import { readFileSync } from "node:fs";

import { lineHeaders } from "../integrations/claude-code-plugin/lib/line-of-work.mjs";
import { repoHeader, repoIdentity } from "../integrations/claude-code-plugin/lib/loom-client.mjs";
import { shouldRecall } from "../integrations/claude-code-plugin/lib/prompt-pack.mjs";
import {
  acceptedSections,
  recallBody,
  recallBoundMs,
  recallSettings,
  renderRecall,
} from "../integrations/claude-code-plugin/lib/prompt-recall.mjs";
import { recallHeaders } from "../integrations/claude-code-plugin/lib/recall-gate.mjs";

const { minConf, topK, budget, maxChars, format } = recallSettings();

function body({ remote, session_id, prompt, ...identity }) {
  if (!shouldRecall(prompt, false)) throw new Error(`the hook asks nothing for this prompt: ${prompt}`);
  const scope = { ...identity, repo: repoIdentity(remote) };
  const payload = { session_id };
  return {
    body: recallBody(scope, payload, prompt, { budget, topK, deadlineMs: recallBoundMs() }),
    headers: {
      ...lineHeaders({ lineage: session_id }),
      ...repoHeader(scope),
      ...recallHeaders(payload, { trigger: "first_prompt", repoIds: [scope.repo.id] }),
    },
  };
}

function render(res) {
  const accepted = acceptedSections(res, minConf);
  const { text, seen, printed } = renderRecall(res, [], { maxChars, accepted, format });
  return { text, cites: seen, records: printed };
}

const answer = { body, render }[process.argv[2]];
const lines = readFileSync(0, "utf8").split("\n").filter(Boolean);
process.stdout.write(lines.map((line) => `${JSON.stringify(answer(JSON.parse(line)))}\n`).join(""));
