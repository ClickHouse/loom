// What the code hook prints for a call it lets run, per client: the only allow
// literals, so every path that lets a call run prints the same bytes. No
// imports: the code hook's entry loads this before anything that could fail or
// hang, and each adapter's ALLOW_OUTPUT is read from it. Claude Code and Codex
// read empty output as allow, Copilot CLI an object with no decision as its
// default. Gemini CLI reads stdout as JSON only, so its allow is an empty
// object; OpenCode runs the hook in its own process, where an allow prints
// nothing and returns.

// Cursor (Grok Build): its hook reference lists `permission` as the one
// required preToolUse output and says output its schema rejects blocks the
// call. `{}` names no permission; `{"permission":"allow"}` would grant one, and
// a command the user's own rules ask about must not run unasked on this hook's
// word. Unverified: no hook has run in Cursor, so whether Cursor accepts `{}`
// as allow is not known.
export const CURSOR_ALLOW = "{}";

export const ALLOW_BY_CLIENT = Object.freeze({
  "claude-code": "",
  codex: "",
  cursor: CURSOR_ALLOW,
  copilot: "{}",
  gemini: "{}",
  opencode: "",
});
