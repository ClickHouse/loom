#!/usr/bin/env node
// The model of `run.py session --fake`: it plays the script of a chain, one list of tool calls
// for each turn of the person, and ends each turn with a line of text. A request is billed as
// a quarter of its bytes, so what a hook adds to a session costs the session money.
//
//   node fake_model.mjs <chain file> <checkout>
//
// Prints its URL. `$CHECKOUT` in the script is the checkout's directory: the client's file
// tools take whole paths.
import fs from "node:fs";

import { answerMessage, startFake } from "../../integrations/claude-code-plugin/tests/e2e/agent-session.mjs";

const [, , chain, checkout] = process.argv;
const [{ script }] = JSON.parse(fs.readFileSync(chain, "utf8").replaceAll("$CHECKOUT", checkout));

const blocks = (message, type) =>
  Array.isArray(message.content) ? message.content.filter((block) => block.type === type).length : 0;

/** The script's next tool call: the turn follows from the answers that called no tool, the
 *  call from the tool results since the last of them. Undefined at the end of a turn. */
function nextCall(messages) {
  const ends = messages.flatMap((m, at) => (m.role === "assistant" && !blocks(m, "tool_use") ? [at] : []));
  const since = messages.slice((ends.at(-1) ?? -1) + 1);
  return script[ends.length]?.[since.reduce((n, m) => n + blocks(m, "tool_result"), 0)];
}

const fake = await startFake(0, {
  messages(body, res) {
    // The client asks for a few words with no tools: they are no step of the script.
    const call = body.tools?.length ? nextCall(body.messages) : undefined;
    const usage = { input_tokens: Math.ceil(Buffer.byteLength(JSON.stringify(body)) / 4), output_tokens: 20 };
    answerMessage(body, res, { call, text: "Done.", usage });
  },
});
console.log(fake.url);
