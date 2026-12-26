// Local evidence for a disposable client run. No lookup arguments,
// identifiers, source, responses or prompt text enter the report.
import fs from "node:fs";
import { hookClient } from "./hook-client.mjs";
import { sessionStatePath, writePrivateFile } from "./tmp-state.mjs";

export function promptReceipt(session, lookup, action, recheck, bytes) {
  try {
    const client = hookClient();
    if (!["codex", "claude-code"].includes(client) || typeof session !== "string" || !session.trim()) return;
    const file = sessionStatePath("prompt-decisions", session, { ext: ".jsonl" });
    const st = fs.lstatSync(file, { throwIfNoEntry: false });
    if (st && (!st.isFile() || st.size > 32 * 1024)) return;
    const route = lookup?.localRead ? "edit" : lookup?.op?.slice(5) || "none";
    const row = { client, route, action, recheck, bytes };
    writePrivateFile(file, JSON.stringify(row) + "\n", { append: true });
  } catch {
    // Missing observations remain unknown. Never delay or change the prompt.
  }
}
