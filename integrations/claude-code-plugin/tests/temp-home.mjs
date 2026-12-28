// Imported first by every test file: a recalled-data block's id key is created under
// ~/.loom (lib/prompt-recall.mjs), so HOME points at a fresh temporary directory and
// the runner's real home is never written (USERPROFILE too: os.homedir() reads it on
// Windows). recall-key-home.test.mjs checks the import. The session rule's variables
// go too, before any lib module reads them: a Claude Code session names its root in
// every shell command it runs, and a root that is not under this home reads flagged
// (lib/session-protection.mjs).
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const home = fs.mkdtempSync(path.join(os.tmpdir(), "loom-test-home-"));
process.env.HOME = home;
process.env.USERPROFILE = home;
for (const name of ["LOOM_SESSION_PROTECTION_ROOT", "LOOM_SESSION_PROTECTION_SHELL_ROOT", "LOOM_GATE_OFF"])
  delete process.env[name];
process.on("exit", () => fs.rmSync(home, { recursive: true, force: true }));
