// What the code hook prints for a call it lets run, per client: the only allow
// literals, so every path that lets a call run prints the same bytes. No
// imports: the code hook's entry loads this before anything that could fail or
// hang, and each adapter's ALLOW_OUTPUT is read from it. Claude Code and Codex
// read empty output as allow, Copilot CLI an object with no decision as its
// default.

// Cursor (Grok Build) blocks a call whose preToolUse hook prints output its
// schema rejects, empty output included, so its allow is a JSON object. `{}`
// passes the schema and names no permission; `{"permission":"allow"}` would
// grant one, and a command the user's own rules ask about must not run unasked
// on this hook's word.
export const CURSOR_ALLOW = "{}";

export const ALLOW_BY_CLIENT = Object.freeze({
  "claude-code": "",
  codex: "",
  cursor: CURSOR_ALLOW,
  copilot: "{}",
});
