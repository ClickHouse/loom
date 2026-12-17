// Text a hook hands its host, written so that its reader sees every character
// of it. A memory, an index's name or a server's line can hold a character
// that is not drawn: it reaches the host as its escape, as the server's MCP
// transport writes it in a tool result (`json_literal` in
// server/core/invisible_chars.py). tests/fixtures/hook_text_rows.json holds
// both to one table.

import { INVISIBLE_CLASS } from "./code-shunt.mjs";

// What is not drawn: the characters that render as nothing, DEL and the C1
// controls, the line and paragraph separators, and every C0 control but the
// tab and the two line ends.
const NOT_DRAWN = new RegExp(`[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f-\\x9f\\u2028\\u2029${INVISIBLE_CLASS}]`, "gu");

/** `c` as its escape: `\uXXXX`, or `\u{…}` past U+FFFF. */
export function escaped(c) {
  const hex = c.codePointAt(0).toString(16);
  return hex.length > 4 ? `\\u{${hex}}` : `\\u${hex.padStart(4, "0")}`;
}

/** `text` as a hook hands it to its host: each character that is not drawn as
 *  its escape, tabs, line ends and every other character as they are; "" for
 *  no text. An escape holds none of those characters, so a text written twice
 *  is the text written once. Nothing is cut. */
export function hostText(text) {
  return String(text ?? "").replace(NOT_DRAWN, escaped);
}

/** A copy of a hook's JSON `answer` with every string in it, at any depth,
 *  written as `hostText` writes it. What lies under `updatedInput` is copied
 *  as given: a replaced tool input is data the tool reads. */
export function hostAnswer(answer) {
  if (typeof answer === "string") return hostText(answer);
  if (Array.isArray(answer)) return answer.map(hostAnswer);
  if (!answer || typeof answer !== "object") return answer;
  return Object.fromEntries(
    Object.entries(answer).map(([key, value]) => [key, key === "updatedInput" ? value : hostAnswer(value)]),
  );
}
