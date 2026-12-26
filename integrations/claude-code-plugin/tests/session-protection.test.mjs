import "./temp-home.mjs";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { afterEach, beforeEach, test } from "node:test";

import {
  PROTECTION_ENV,
  UNKEPT_ROOT,
  bindProtectionAlias,
  createProtectionRoot,
  envProtected,
  findProtectionAlias,
  flagRoot,
  flagSession,
  protectionHoldPath,
  protectionName,
  protectSession,
  sessionIsProtected,
  sessionProtection,
  SessionProtectionUnavailable,
  startProtection,
  sweepProtection,
  unkeptNotice,
} from "../lib/session-protection.mjs";
import { sweepStaleStateFiles } from "../lib/tmp-state.mjs";

const owned = new Set();
function directory() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "loom-protection-test-"));
  owned.add(base);
  return base;
}
// Each test's own temp directory, where a session's hold goes.
const systemTmp = os.tmpdir();
beforeEach(() => {
  process.env.TMPDIR = fs.mkdtempSync(path.join(systemTmp, "loom-protection-tmp-"));
  owned.add(process.env.TMPDIR);
});
// A directory the hooks can read but not write to; root writes to it all the same.
const UNWRITABLE = { skip: process.getuid?.() === 0 };
function fixture() {
  const base = directory();
  const root = createProtectionRoot({ base });
  return { base, root, dir: path.join(base, root.id) };
}
afterEach(() => {
  for (const base of owned) fs.rmSync(base, { recursive: true, force: true });
  owned.clear();
});

if (process.platform === "win32") {
  test("native Windows refuses POSIX capsule authority without changing state", () => {
    const base = directory();
    const root = { base, id: "00000000-0000-0000-0000-000000000000" };
    const dir = path.join(base, root.id);
    fs.mkdirSync(dir);
    fs.writeFileSync(path.join(dir, "root.json"), JSON.stringify({ version: 1, id: root.id }));
    fs.writeFileSync(path.join(dir, "state"), "0\n");
    assert.throws(() => createProtectionRoot({ base }), SessionProtectionUnavailable);
    assert.equal(sessionIsProtected(root), true);
    assert.throws(() => protectSession(root), SessionProtectionUnavailable);
    assert.throws(() => bindProtectionAlias(root, "codex", "native-thread"), SessionProtectionUnavailable);
    assert.throws(() => findProtectionAlias("codex", "native-thread", { base }), SessionProtectionUnavailable);
    assert.equal(fs.readFileSync(path.join(dir, "state"), "utf8"), "0\n");
    assert.deepEqual(fs.readdirSync(base), [root.id]);
  });

  test("native Windows holds a flagged session in the temp directory alone", () => {
    const base = directory();
    const tmp = directory();
    assert.equal(flagSession("codex", "native-thread", { base, env: {}, tmp }), null);
    assert.deepEqual(sessionProtection("codex", "native-thread", { base, env: {}, tmp }), {
      root: null,
      protected: true,
    });
    assert.deepEqual(fs.readdirSync(base), []);
  });
} else {
  test("new state is private, content-free and clean", () => {
    const { root, dir } = fixture();
    assert.equal(sessionIsProtected(root), false);
    assert.deepEqual(fs.readdirSync(dir).sort(), ["root.json", "state"]);
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, "root.json"))), { version: 1, id: root.id });
    for (const file of [dir, path.join(dir, "root.json"), path.join(dir, "state")]) {
      assert.equal(fs.statSync(file).mode & 0o077, 0);
    }
  });

  test("protection persists across observers and never changes another lineage", () => {
    const { base, root, dir } = fixture();
    const other = createProtectionRoot({ base });
    const before = fs.readFileSync(path.join(dir, "state"));
    protectSession(root);
    protectSession(root);
    const restoredPointer = JSON.parse(JSON.stringify(root));
    assert.equal(sessionIsProtected(restoredPointer), true);
    assert.equal(sessionIsProtected(other), false);
    assert.ok(fs.readFileSync(path.join(dir, "state")).subarray(0, before.length).equals(before));
  });

  test("a child can durably protect the shared root before returning", () => {
    const { root } = fixture();
    const source = `import {protectSession} from ${JSON.stringify(new URL("../lib/session-protection.mjs", import.meta.url).href)};
      protectSession(JSON.parse(process.argv[1]));`;
    const child = spawnSync(process.execPath, ["--input-type=module", "-e", source, JSON.stringify(root)], {
      encoding: "utf8",
      timeout: 5000,
    });
    assert.equal(child.error, undefined);
    assert.equal(child.status, 0, child.stderr);
    assert.equal(sessionIsProtected(root), true);
  });

  for (const value of ["", "0", "0\n1", "{}", "0\n1\n"]) {
    test(`an incomplete or non-clean state refuses (${JSON.stringify(value)})`, () => {
      const { root, dir } = fixture();
      fs.writeFileSync(path.join(dir, "state"), value);
      assert.equal(sessionIsProtected(root), true);
    });
  }

  for (const file of ["root.json", "state"]) {
    test(`a missing ${file} never becomes a new clean lineage`, () => {
      const { root, dir } = fixture();
      fs.unlinkSync(path.join(dir, file));
      assert.equal(sessionIsProtected(root), true);
      assert.throws(() => protectSession(root), SessionProtectionUnavailable);
    });
  }

  test("damaged or mismatched root identity refuses", () => {
    const { root, dir } = fixture();
    fs.writeFileSync(path.join(dir, "root.json"), "{");
    assert.equal(sessionIsProtected(root), true);
    assert.throws(() => protectSession(root), { message: "Session protection state could not be confirmed" });
    assert.equal(sessionIsProtected({ ...root, id: "../outside" }), true);
    assert.equal(sessionIsProtected(undefined), true);
  });

  for (const kind of ["symlink", "hardlink", "permissions"]) {
    test(`a planted ${kind} is refused without altering its target`, () => {
      const { root, dir } = fixture();
      const state = path.join(dir, "state");
      const target = path.join(dir, "target");
      fs.writeFileSync(target, "preserve", { mode: 0o600 });
      if (kind === "permissions") {
        fs.chmodSync(state, 0o666);
      } else {
        fs.unlinkSync(state);
        if (kind === "symlink") fs.symlinkSync(target, state);
        else fs.linkSync(target, state);
      }
      assert.equal(sessionIsProtected(root), true);
      assert.throws(() => protectSession(root), SessionProtectionUnavailable);
      assert.equal(fs.readFileSync(target, "utf8"), "preserve");
    });
  }

  test("unsafe roots and relative storage refuse without changing permissions", () => {
    const base = directory();
    fs.chmodSync(base, 0o755);
    assert.throws(() => createProtectionRoot({ base }), SessionProtectionUnavailable);
    assert.equal(fs.statSync(base).mode & 0o777, 0o755);
    assert.throws(() => createProtectionRoot({ base: "relative-state" }), SessionProtectionUnavailable);
  });

  test("old state has no time-based reset", () => {
    const { root, dir } = fixture();
    protectSession(root);
    for (const file of [dir, path.join(dir, "root.json"), path.join(dir, "state")]) fs.utimesSync(file, 0, 0);
    assert.equal(sessionIsProtected(root), true);
  });

  test("resume and descendants share their bound lineage across host identities", () => {
    const { base, root } = fixture();
    bindProtectionAlias(root, "codex", "parent-thread");
    bindProtectionAlias(root, "codex", "child-thread");
    bindProtectionAlias(root, "claude-code", "nested-session");
    const child = findProtectionAlias("codex", "child-thread", { base });
    assert.equal(sessionIsProtected(child), false);
    protectSession(child);
    for (const [host, identity] of [
      ["codex", "parent-thread"],
      ["codex", "child-thread"],
      ["claude-code", "nested-session"],
    ]) {
      assert.equal(sessionIsProtected(findProtectionAlias(host, identity, { base })), true);
    }
    const unrelated = createProtectionRoot({ base });
    bindProtectionAlias(unrelated, "claude-code", "parent-thread");
    assert.equal(sessionIsProtected(findProtectionAlias("claude-code", "parent-thread", { base })), false);
  });

  test("an existing alias cannot replace a marked root with a clean one", () => {
    const { base, root } = fixture();
    bindProtectionAlias(root, "codex", "session");
    protectSession(root);
    bindProtectionAlias(root, "codex", "session");
    const clean = createProtectionRoot({ base });
    assert.throws(() => bindProtectionAlias(clean, "codex", "session"), SessionProtectionUnavailable);
    const resumed = findProtectionAlias("codex", "session", { base });
    assert.equal(resumed.id, root.id);
    assert.equal(sessionIsProtected(resumed), true);
  });

  test("a missing alias finds no root, and damaged resume metadata never creates clean state", () => {
    const { base, root } = fixture();
    assert.equal(findProtectionAlias("codex", "missing", { base }), undefined);
    bindProtectionAlias(root, "codex", "session");
    const aliases = path.join(base, "aliases");
    const [name] = fs.readdirSync(aliases);
    const file = path.join(aliases, name);
    const saved = fs.readFileSync(file);
    fs.writeFileSync(file, "{");
    assert.throws(() => findProtectionAlias("codex", "session", { base }), SessionProtectionUnavailable);
    assert.throws(() => bindProtectionAlias(root, "codex", "session"), SessionProtectionUnavailable);
    assert.equal(fs.readFileSync(file, "utf8"), "{");
    fs.writeFileSync(file, saved);
    fs.unlinkSync(path.join(base, root.id, "state"));
    assert.equal(sessionIsProtected(findProtectionAlias("codex", "session", { base })), true);
  });

  test("a start binds its own root again, a child its shell's, a fork its parent's, any other a new one", () => {
    const base = directory();
    const first = startProtection("claude-code", "S1", { base, env: {} });
    assert.equal(first.protected, false);
    // A resume or a compaction, whatever the id's case.
    assert.equal(startProtection("claude-code", "s1", { base, env: {} }).root.id, first.root.id);
    const fork = startProtection("claude-code", "F1", { parents: ["", "s1"], base, env: {} });
    assert.equal(fork.root.id, first.root.id);
    const child = startProtection("claude-code", "C1", { base, env: { [PROTECTION_ENV]: first.root.id } });
    assert.equal(child.root.id, first.root.id);
    const other = startProtection("claude-code", "O1", { base, env: {} });
    assert.notEqual(other.root.id, first.root.id);
    // The same id under another host is another session.
    assert.notEqual(startProtection("codex", "S1", { base, env: {} }).root.id, first.root.id);
    // The child flags the root it shares: the session and its fork read it too.
    assert.equal(flagSession("claude-code", "C1", { base, env: {} }).id, first.root.id);
    for (const session of ["S1", "F1", "C1"]) {
      assert.equal(sessionProtection("claude-code", session, { base, env: {} }).protected, true, session);
    }
    assert.equal(sessionProtection("claude-code", "O1", { base, env: {} }).protected, false);
    assert.equal(sessionProtection("codex", "S1", { base, env: {} }).protected, false);
    // A later start of a flagged session stays flagged.
    assert.equal(startProtection("claude-code", "S1", { base, env: {} }).protected, true);
  });

  test("a session with no state reads unflagged; the root its environment names decides", () => {
    const { base, root } = fixture();
    assert.deepEqual(sessionProtection("claude-code", "none", { base, env: {} }), { root: null, protected: false });
    const named = { [PROTECTION_ENV]: root.id };
    assert.deepEqual(sessionProtection("claude-code", "none", { base, env: named }), { root, protected: false });
    protectSession(root);
    assert.equal(sessionProtection("claude-code", "none", { base, env: named }).protected, true);
    // A value that names no root it can read is damaged state: flagged, and a child
    // started under it binds a new root, flagged.
    for (const value of ["not-a-root", UNKEPT_ROOT]) {
      const damaged = { [PROTECTION_ENV]: value };
      assert.equal(sessionProtection("claude-code", "none", { base, env: damaged }).protected, true, value);
      const kid = startProtection("claude-code", `kid-${value}`, { base, env: damaged });
      assert.equal(kid.protected, true, value);
      assert.notEqual(kid.root.id, root.id);
      assert.equal(sessionProtection("claude-code", `kid-${value}`, { base, env: {} }).protected, true, value);
    }
  });

  test("the CLI's declaration in the environment names no root: a session started under it is not flagged", () => {
    const base = directory();
    const env = { LOOM_SESSION_PROTECTION: "v1" };
    assert.equal(PROTECTION_ENV, "LOOM_SESSION_PROTECTION_ROOT");
    assert.deepEqual(sessionProtection("claude-code", "s", { base, env }), { root: null, protected: false });
    const start = startProtection("claude-code", "s", { base, env });
    assert.equal(start.protected, false);
    assert.equal(sessionProtection("claude-code", "s", { base, env }).protected, false);
  });

  test("a new binding is flagged when a session it descends from is flagged, unreadable or unknown", () => {
    const base = directory();
    const shell = startProtection("claude-code", "shell", { base, env: {} }).root;
    const parent = startProtection("claude-code", "parent", { base, env: {} }).root;
    protectSession(parent);
    // A fork of a flagged session started from another session's shell binds the
    // shell's root, flagged: its output goes to that session.
    const fork = startProtection("claude-code", "fork", {
      parents: ["parent"],
      forked: true,
      base,
      env: { [PROTECTION_ENV]: shell.id },
    });
    assert.deepEqual(fork, { root: shell, protected: true });
    assert.equal(sessionProtection("claude-code", "shell", { base, env: {} }).protected, true);
    // A fork whose parent is unknown: a new root, flagged before any read.
    const unknown = startProtection("claude-code", "orphan", { parents: ["", "orphan"], forked: true, base, env: {} });
    assert.equal(unknown.protected, true);
    assert.notEqual(unknown.root.id, parent.id);
    // The same parents for a session that is no fork: its own lineage, clean.
    assert.equal(startProtection("claude-code", "fresh", { parents: ["", "fresh"], base, env: {} }).protected, false);
    // A parent whose alias cannot be read.
    startProtection("claude-code", "broken", { base, env: {} });
    const aliases = path.join(base, "aliases");
    const broken = crypto
      .createHash("sha256")
      .update(JSON.stringify(["claude-code", "broken"]))
      .digest("hex");
    fs.writeFileSync(path.join(aliases, `${broken}.json`), "{");
    const ofBroken = startProtection("claude-code", "of-broken", { parents: ["broken"], forked: true, base, env: {} });
    assert.equal(ofBroken.protected, true);
    assert.ok(ofBroken.root);
  });

  test("a start names its root in its environment, which a flag another process sets reaches", () => {
    const base = directory();
    const env = {};
    const { root } = startProtection("claude-code", "s", { base, env });
    assert.equal(env[PROTECTION_ENV], root.id);
    assert.equal(envProtected(env, { base }), false);
    // A subagent's hook flags the session: this process reads it at its next request.
    flagSession("claude-code", "s", { base, env: {} });
    assert.equal(envProtected(env, { base }), true);
    // State that could not be kept is named unkept, which reads flagged.
    const file = path.join(base, "file");
    fs.writeFileSync(file, "");
    const unkept = {};
    assert.deepEqual(startProtection("claude-code", "s", { base: path.join(file, "v1"), env: unkept }), {
      root: null,
      protected: true,
      unkept: unkeptNotice(true),
    });
    assert.equal(unkept[PROTECTION_ENV], UNKEPT_ROOT);
    assert.equal(envProtected(unkept, { base }), true);
    assert.equal(protectionName({ root: null, protected: false }), "");
  });

  test("a damaged alias reads flagged, and a start keeps nothing new for it", () => {
    const base = directory();
    startProtection("codex", "thread", { base, env: {} });
    const aliases = path.join(base, "aliases");
    const [name] = fs.readdirSync(aliases);
    fs.writeFileSync(path.join(aliases, name), "{");
    assert.deepEqual(sessionProtection("codex", "thread", { base, env: {} }), { root: null, protected: true });
    assert.deepEqual(startProtection("codex", "thread", { base, env: {} }), {
      root: null,
      protected: true,
      unkept: unkeptNotice(true),
    });
    // A flag from any later hook makes no root the alias could not name.
    const roots = () => fs.readdirSync(base).filter((n) => n.length === 36);
    const before = roots();
    assert.equal(flagSession("codex", "thread", { base, env: {} }), null);
    assert.equal(flagSession("codex", "thread", { base, env: {} }), null);
    assert.deepEqual(roots(), before);
    assert.equal(fs.existsSync(protectionHoldPath("thread")), true);
  });

  test("a held session flags its own root at its next start, and its fork and shell child start flagged", () => {
    const base = directory();
    // Held with a root left unflagged: the flag of a mirrored answer could not be written.
    const own = startProtection("claude-code", "held", { base, env: {} }).root;
    const hold = protectionHoldPath("held");
    fs.writeFileSync(hold, "{}");
    assert.equal(sessionIsProtected(own), false);
    const env = {};
    assert.deepEqual(startProtection("claude-code", "held", { base, env }), { root: own, protected: true });
    assert.equal(sessionIsProtected(own), true);
    // The shell's children bind the root it names, now flagged.
    const child = startProtection("claude-code", "child", { base, env: { ...env } });
    assert.deepEqual(child, { root: own, protected: true });
    // Held with no root at all (a start that kept none): a fork of it is flagged.
    fs.writeFileSync(protectionHoldPath("rootless"), "{}");
    const fork = startProtection("claude-code", "fork", { parents: ["rootless"], forked: true, base, env: {} });
    assert.equal(fork.protected, true);
    assert.equal(sessionIsProtected(fork.root), true);
    // A fork of a session neither held nor flagged is not.
    startProtection("claude-code", "clean", { base, env: {} });
    const ofClean = startProtection("claude-code", "of-clean", { parents: ["clean"], forked: true, base, env: {} });
    assert.equal(ofClean.protected, false);
  });

  test("a start that cannot bind its alias holds the session, which its later hooks read flagged", UNWRITABLE, () => {
    const base = directory();
    startProtection("claude-code", "first", { base, env: {} });
    const aliases = path.join(base, "aliases");
    fs.chmodSync(aliases, 0o500);
    const env = {};
    const start = startProtection("claude-code", "S", { base, env });
    assert.deepEqual(start, { root: null, protected: true, unkept: unkeptNotice(true) });
    assert.equal(env[PROTECTION_ENV], UNKEPT_ROOT);
    assert.equal(fs.existsSync(protectionHoldPath("s")), true);
    // A later hook of the session: its host starts it, with no root in its environment.
    assert.deepEqual(sessionProtection("claude-code", "s", { base, env: {} }), { root: null, protected: true });
    // Its resume binds a flagged root once the alias can be written.
    fs.chmodSync(aliases, 0o700);
    const resumed = startProtection("claude-code", "s", { base, env: {} });
    assert.equal(sessionIsProtected(resumed.root), true);
    assert.equal(sessionProtection("claude-code", "s", { base, env: {} }).root.id, resumed.root.id);
  });

  test("each start of a held session dates its hold again, which the stale sweep counts from", () => {
    const file = path.join(directory(), "file");
    fs.writeFileSync(file, "");
    // No state can be kept under a file: the session's hold alone keeps it flagged.
    const unkept = { base: path.join(file, "v1"), env: {} };
    const day = 24 * 60 * 60 * 1000;
    const now = Date.now();
    assert.equal(startProtection("claude-code", "held-long", { ...unkept, now }).protected, true);
    const hold = protectionHoldPath("held-long");
    const written = new Date(now - 80 * day);
    fs.utimesSync(hold, written, written);
    startProtection("claude-code", "held-long", { ...unkept, now });
    assert.ok(Math.abs(fs.statSync(hold).mtimeMs - now) < 1000);
    // 160 days after it was written, 80 after the session's last start.
    sweepStaleStateFiles({ now: now + 80 * day });
    assert.equal(fs.existsSync(hold), true);
    // Its resume, once the state can be kept, binds a flagged root.
    assert.equal(
      sessionIsProtected(startProtection("claude-code", "held-long", { base: directory(), env: {} }).root),
      true,
    );
  });

  test("a flagged binding holds the session and flags its root before the alias names it", UNWRITABLE, () => {
    const base = directory();
    const shell = startProtection("claude-code", "shell", { base, env: {} }).root;
    const parent = startProtection("claude-code", "parent", { base, env: {} }).root;
    protectSession(parent);
    fs.chmodSync(path.join(base, "aliases"), 0o500);
    const fork = startProtection("claude-code", "fork", {
      parents: ["parent"],
      forked: true,
      base,
      env: { [PROTECTION_ENV]: shell.id },
    });
    assert.equal(fork.root, null);
    // The alias was never written, but the root it would name is flagged, and the fork held.
    assert.equal(sessionIsProtected(shell), true);
    assert.equal(sessionProtection("claude-code", "fork", { base, env: {} }).protected, true);
    // A flagged binding that succeeds is held all the same, from before its first write.
    fs.chmodSync(path.join(base, "aliases"), 0o700);
    assert.equal(startProtection("codex", "orphan", { forked: true, base, env: {} }).protected, true);
    assert.equal(fs.existsSync(protectionHoldPath("orphan")), true);
    assert.equal(fs.existsSync(protectionHoldPath("shell")), false);
  });

  test("where no root is kept, a flag holds the session alone, and its resume and forks start flagged", () => {
    const base = directory();
    const windows = (extra = {}) => ({ base, env: {}, platform: "win32", ...extra });
    assert.deepEqual(sessionProtection("codex", "W", windows()), { root: null, protected: false });
    assert.equal(flagSession("codex", "W", windows()), null);
    // The session's next hook process reads the hold.
    assert.deepEqual(sessionProtection("codex", "w", windows()), { root: null, protected: true });
    const env = {};
    assert.deepEqual(startProtection("codex", "w", windows({ env })), { root: null, protected: true });
    assert.equal(env[PROTECTION_ENV], UNKEPT_ROOT);
    const fork = startProtection("codex", "fork", windows({ parents: ["w"], forked: true }));
    assert.deepEqual(fork, { root: null, protected: true });
    assert.equal(fs.existsSync(protectionHoldPath("fork")), true);
    // A fork of a session never held starts unflagged, and nothing is kept for it.
    const clean = startProtection("codex", "of-clean", windows({ parents: ["clean"], forked: true }));
    assert.deepEqual(clean, { root: null, protected: false });
    assert.deepEqual(fs.readdirSync(base), []);
  });

  test("a flag that cannot be kept holds the session", () => {
    const file = path.join(directory(), "file");
    fs.writeFileSync(file, "");
    assert.equal(flagSession("claude-code", "Lost", { base: path.join(file, "v1"), env: {} }), null);
    assert.equal(sessionProtection("claude-code", "lost", { base: directory(), env: {} }).protected, true);
  });

  test("a root PROTECTION_ENV names is flagged by its name, false where the flag cannot be kept", UNWRITABLE, () => {
    const { base, root, dir } = fixture();
    assert.equal(flagRoot(root.id, { base }), true);
    assert.equal(sessionIsProtected(root), true);
    // A name that is no root reads flagged already.
    assert.equal(flagRoot(UNKEPT_ROOT, { base }), true);
    const other = createProtectionRoot({ base });
    fs.chmodSync(path.join(base, other.id, "state"), 0o400);
    assert.equal(flagRoot(other.id, { base }), false);
    assert.equal(fs.readFileSync(path.join(dir, "state"), "utf8"), "0\n1\n");
  });

  test("a session with no state is flagged through a root bound to it then", () => {
    const base = directory();
    const root = flagSession("claude-code", "late", { base, env: {} });
    assert.equal(sessionIsProtected(root), true);
    assert.equal(sessionProtection("claude-code", "late", { base, env: {} }).root.id, root.id);
    assert.equal(flagSession("claude-code", "", { base, env: {} }), null);
  });

  test("the sweep removes old state of sessions never flagged, once a day, and keeps flagged state", () => {
    const base = directory();
    const day = 24 * 60 * 60 * 1000;
    const now = Date.now();
    const age = (file, ms) => fs.utimesSync(file, new Date(now - ms), new Date(now - ms));
    const aliasFile = (session) =>
      `${crypto
        .createHash("sha256")
        .update(JSON.stringify(["claude-code", session]))
        .digest("hex")}.json`;
    const old = startProtection("claude-code", "old", { base, env: {} }).root;
    const flagged = startProtection("claude-code", "flagged", { base, env: {} }).root;
    protectSession(flagged);
    const young = startProtection("claude-code", "young", { base, env: {} }).root;
    // A root an old alias and a young one share stays with both while the young one names it.
    const shared = startProtection("claude-code", "shared-old", { base, env: {} }).root;
    startProtection("claude-code", "shared-young", { base, env: { [PROTECTION_ENV]: shared.id } });
    // A session first started long ago and started again since: its start dated the alias again.
    const resumed = startProtection("claude-code", "resumed", { base, env: {} }).root;
    // An old, unflagged root no alias names: another client's, such as the SDK's, which binds no alias.
    const unaliased = createProtectionRoot({ base });
    const aliases = path.join(base, "aliases");
    for (const session of ["old", "flagged", "shared-old", "resumed"])
      age(path.join(aliases, aliasFile(session)), 100 * day);
    for (const root of [old, flagged, shared, resumed, unaliased]) age(path.join(base, root.id, "state"), 100 * day);
    startProtection("claude-code", "resumed", { base, env: {}, now });
    assert.equal(sweepProtection({ base, now, keepMs: 90 * day }), 2);
    assert.deepEqual(
      fs
        .readdirSync(base)
        .filter((n) => n.length === 36)
        .sort(),
      [flagged.id, young.id, shared.id, resumed.id, unaliased.id].sort(),
    );
    assert.equal(sessionIsProtected(unaliased), false);
    assert.equal(sessionProtection("claude-code", "old", { base, env: {} }).root, null);
    assert.equal(sessionProtection("claude-code", "flagged", { base, env: {} }).protected, true);
    for (const session of ["shared-old", "shared-young"])
      assert.equal(sessionProtection("claude-code", session, { base, env: {} }).root.id, shared.id, session);
    assert.equal(sessionProtection("claude-code", "resumed", { base, env: {} }).root.id, resumed.id);
    // Not again within the day.
    fs.rmSync(path.join(base, young.id), { recursive: true });
    assert.equal(sweepProtection({ base, now: now + day - 1, keepMs: 0 }), 0);
  });

  test("an alias the sweep cannot read is kept, and keeps no old, unflagged pair beside it", () => {
    const base = directory();
    const now = Date.now();
    const old = new Date(now - 100 * 24 * 60 * 60 * 1000);
    const root = startProtection("claude-code", "old", { base, env: {} }).root;
    const aliases = path.join(base, "aliases");
    const [pair] = fs.readdirSync(aliases);
    for (const file of [path.join(aliases, pair), path.join(base, root.id, "state")]) fs.utimesSync(file, old, old);
    // An alias a start stopped part way left empty: its session reads flagged.
    const damaged = path.join(aliases, `${"d".repeat(64)}.json`);
    fs.writeFileSync(damaged, "", { mode: 0o600 });
    fs.utimesSync(damaged, old, old);
    assert.equal(sweepProtection({ base, now, keepMs: 1000 }), 2);
    assert.deepEqual(fs.readdirSync(aliases), [path.basename(damaged)]);
    assert.equal(fs.existsSync(path.join(base, root.id)), false);
    assert.equal(sessionProtection("claude-code", "old", { base, env: {} }).root, null);
  });
}
