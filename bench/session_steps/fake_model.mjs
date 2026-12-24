#!/usr/bin/env node
// The model of `run.py session --fake`: it plays a script, one list of tool calls for each turn
// of the person, and ends each turn with the text after them, or a word. A request is billed as
// a quarter of its bytes, so what a hook adds to a session costs the session money.
//
//   node fake_model.mjs <script file> <checkout>
//
// Prints its URL. `$CHECKOUT` in the script is the checkout's directory: the client's file
// tools take whole paths.
import fs from "node:fs";

import { answerMessage, startFake } from "../../integrations/claude-code-plugin/tests/e2e/agent-session.mjs";

const [, , file, checkout] = process.argv;
const script = JSON.parse(fs.readFileSync(file, "utf8").replaceAll("$CHECKOUT", checkout));

const blocks = (message, type) =>
  Array.isArray(message.content) ? message.content.filter((block) => block.type === type).length : 0;

/** The script's next step, a tool call or the turn's text: the turn follows from the answers that
 *  called no tool, the step from the tool results since the last of them. Undefined at the end of
 *  a turn with no text of its own. */
function nextStep(messages) {
  const ends = messages.flatMap((m, at) => (m.role === "assistant" && !blocks(m, "tool_use") ? [at] : []));
  const since = messages.slice((ends.at(-1) ?? -1) + 1);
  return script[ends.length]?.[since.reduce((n, m) => n + blocks(m, "tool_result"), 0)];
}

const fake = await startFake(0, {
  messages(body, res) {
    // The client asks for a few words with no tools: they are no step of the script.
    const step = body.tools?.length ? nextStep(body.messages) : undefined;
    const said = typeof step === "string";
    const usage = { input_tokens: Math.ceil(Buffer.byteLength(JSON.stringify(body)) / 4), output_tokens: 20 };
    answerMessage(body, res, { call: said ? null : step, text: said ? step : "Done.", usage });
  },
});
console.log(fake.url);
