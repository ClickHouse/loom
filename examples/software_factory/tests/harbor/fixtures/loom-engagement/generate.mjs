// Writes session.jsonl: the transcript rows Claude Code 2.1.326 records for the Loom
// plugin's hooks, holding text the plugin's own renderers print around server text.
// Run from the repository root: node examples/software_factory/tests/harbor/fixtures/loom-engagement/generate.mjs
import { writeFileSync } from "node:fs";
import { contextPayload } from "../../../../../../integrations/claude-code-plugin/lib/file-context.mjs";
import { packPayload } from "../../../../../../integrations/claude-code-plugin/lib/prompt-pack.mjs";
import { recalledDataBlock } from "../../../../../../integrations/claude-code-plugin/lib/prompt-recall.mjs";
import {
  bundleBlock,
  renderPrimer,
  sessionStartOutput,
} from "../../../../../../integrations/claude-code-plugin/lib/session-start.mjs";

// Server text as a context pack and a file read render it.
const pack = [
  "<taken_up_memories>",
  "- [flask-memory/project/decision/json-provider by=human:maintainer date=2021-05-10] " +
    "JSON goes through the app's provider in src/flask/json/provider.py.",
  "- [session:s1#4 2021-05-11] we talked about the provider",
  "- [guide:flask-memory/3 by=human:maintainer] Keep changes small.",
  "</taken_up_memories>",
].join("\n");
const fileText = [
  "# src/flask/app.py",
  "- [flask-memory/project/pitfall/url%20rules by=human:maintainer] " +
    "Rules registered before the first request (see tests/test_basic.py:120).",
].join("\n");

const primer = renderPrimer({
  project: "flask",
  repo: null,
  rendered: pack,
  codeBlock: "# Loom code index: pallets/flask (code-flask), per-merge fresh.",
  bundle: bundleBlock(
    { summary: "the app object", files: [{ path: "src/flask/app.py", text: "class Flask:" }] },
    new Set(),
  ),
});
const start = sessionStartOutput(primer);
const prompt = packPayload(recalledDataBlock("- [flask-memory/project/decision/json-provider] Use the provider."))
  .hookSpecificOutput.additionalContext;
const read = contextPayload("PostToolUse", [{ rendered: fileText, rel: "src/flask/app.py" }]).hookSpecificOutput
  .additionalContext;
const edit = contextPayload("PreToolUse", [
  { rendered: "# src/flask/helpers.py\nNo memory for this file.", rel: "src/flask/helpers.py" },
]).hookSpecificOutput.additionalContext;

const attachment = (value, extra = {}) => ({ type: "attachment", attachment: value, ...extra });
const rows = [
  // Plain primer: Claude Code adds it at SessionStart and records the reminder it sent.
  attachment(
    {
      type: "hook_success",
      hookName: "SessionStart:startup",
      hookEvent: "SessionStart",
      content: start.trim(),
      stdout: start,
      exitCode: 0,
    },
    {
      rendered: [
        { content: `<system-reminder>\nSessionStart:startup hook success: ${start.trim()}\n</system-reminder>` },
      ],
    },
  ),
  attachment({
    type: "hook_additional_context",
    content: [prompt],
    hookName: "UserPromptSubmit",
    hookEvent: "UserPromptSubmit",
  }),
  attachment({
    type: "hook_additional_context",
    content: [read],
    hookName: "PostToolUse:Read",
    hookEvent: "PostToolUse",
  }),
  attachment({
    type: "hook_additional_context",
    content: [edit],
    hookName: "PreToolUse:Edit",
    hookEvent: "PreToolUse",
  }),
  // A hook's JSON output beside its context, and plain tool-hook output: neither reaches the model.
  attachment(
    {
      type: "hook_success",
      hookName: "PostToolUse:Read",
      hookEvent: "PostToolUse",
      content: "ignored",
      stdout: "ignored\n",
    },
    { rendered: null },
  ),
  { type: "user", message: { role: "user", content: "- [flask-memory/not/hook] typed by the person" } },
];
writeFileSync(new URL("./session.jsonl", import.meta.url), rows.map((row) => JSON.stringify(row)).join("\n") + "\n");
