import "./temp-home.mjs";
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { afterEach, test } from "node:test";

import {
  PROTECTION_ENV,
  bindProtectionAlias,
  createProtectionRoot,
  flagSession,
  mirroredAnswer,
  protectionForAlias,
  protectSession,
  sessionIsProtected,
  sessionProtection,
  SessionProtectionUnavailable,
  startProtection,
  sweepProtection,
} from "../lib/session-protection.mjs";

const owned = new Set();
function directory() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "loom-protection-test-"));
  owned.add(base);
  return base;
}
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
    assert.throws(() => protectionForAlias("codex", "native-thread", { base }), SessionProtectionUnavailable);
    assert.equal(fs.readFileSync(path.join(dir, "state"), "utf8"), "0\n");
    assert.deepEqual(fs.readdirSync(base), [root.id]);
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
    const child = protectionForAlias("codex", "child-thread", { base });
    assert.equal(sessionIsProtected(child), false);
    protectSession(child);
    for (const [host, identity] of [
      ["codex", "parent-thread"],
      ["codex", "child-thread"],
      ["claude-code", "nested-session"],
    ]) {
      assert.equal(sessionIsProtected(protectionForAlias(host, identity, { base })), true);
    }
    const unrelated = createProtectionRoot({ base });
    bindProtectionAlias(unrelated, "claude-code", "parent-thread");
    assert.equal(sessionIsProtected(protectionForAlias("claude-code", "parent-thread", { base })), false);
  });

  test("an existing alias cannot replace a marked root with a clean one", () => {
    const { base, root } = fixture();
    bindProtectionAlias(root, "codex", "session");
    protectSession(root);
    bindProtectionAlias(root, "codex", "session");
    const clean = createProtectionRoot({ base });
    assert.throws(() => bindProtectionAlias(clean, "codex", "session"), SessionProtectionUnavailable);
    const resumed = protectionForAlias("codex", "session", { base });
    assert.equal(resumed.id, root.id);
    assert.equal(sessionIsProtected(resumed), true);
  });

  test("missing or damaged resume metadata never creates clean state", () => {
    const { base, root } = fixture();
    assert.throws(() => protectionForAlias("codex", "missing", { base }), SessionProtectionUnavailable);
    bindProtectionAlias(root, "codex", "session");
    const aliases = path.join(base, "aliases");
    const [name] = fs.readdirSync(aliases);
    const file = path.join(aliases, name);
    const saved = fs.readFileSync(file);
    fs.writeFileSync(file, "{");
    assert.throws(() => protectionForAlias("codex", "session", { base }), SessionProtectionUnavailable);
    assert.throws(() => bindProtectionAlias(root, "codex", "session"), SessionProtectionUnavailable);
    assert.equal(fs.readFileSync(file, "utf8"), "{");
    fs.writeFileSync(file, saved);
    fs.unlinkSync(path.join(base, root.id, "state"));
    assert.equal(sessionIsProtected(protectionForAlias("codex", "session", { base })), true);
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
    // A value that names no root it can read is damaged state: flagged.
    const damaged = { [PROTECTION_ENV]: "not-a-root" };
    assert.equal(sessionProtection("claude-code", "none", { base, env: damaged }).protected, true);
    assert.deepEqual(startProtection("claude-code", "kid", { base, env: damaged }), { root: null, protected: true });
  });

  test("a damaged alias reads flagged, and a start keeps nothing new for it", () => {
    const base = directory();
    startProtection("codex", "thread", { base, env: {} });
    const aliases = path.join(base, "aliases");
    const [name] = fs.readdirSync(aliases);
    fs.writeFileSync(path.join(aliases, name), "{");
    assert.deepEqual(sessionProtection("codex", "thread", { base, env: {} }), { root: null, protected: true });
    assert.deepEqual(startProtection("codex", "thread", { base, env: {} }), { root: null, protected: true });
    assert.equal(flagSession("codex", "thread", { base, env: {} }), null);
  });

  test("a session with no state is flagged through a root bound to it then", () => {
    const base = directory();
    const root = flagSession("claude-code", "late", { base, env: {} });
    assert.equal(sessionIsProtected(root), true);
    assert.equal(sessionProtection("claude-code", "late", { base, env: {} }).root.id, root.id);
    assert.equal(flagSession("claude-code", "", { base, env: {} }), null);
  });

  test("a Loom answer carries the flag in the lead the server gives it", () => {
    for (const response of [
      '{"mirrored": true, "entries": []}',
      ' {"mirrored":true}',
      [
        { type: "text", text: '{"mirrored": true}' },
        { type: "text", text: "Found 2" },
      ],
      { content: [{ type: "text", text: "x" }], structuredContent: { mirrored: true } },
      { mirrored: true },
      { result: { content: [{ type: "text", text: '{"mirrored": true}' }] } },
    ]) {
      assert.equal(mirroredAnswer(response), true, JSON.stringify(response));
    }
    for (const response of [
      undefined,
      null,
      "",
      '{"entries": [{"value": "{\\"mirrored\\": true}"}]}',
      'Found: {"mirrored": true}',
      [{ type: "text", text: "{}" }],
      { mirrored: "true" },
      { structuredContent: { entries: [{ mirrored: true }] } },
    ]) {
      assert.equal(mirroredAnswer(response), false, JSON.stringify(response));
    }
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
    // A root an old alias and a young one share stays while the young one names it.
    const shared = startProtection("claude-code", "shared-old", { base, env: {} }).root;
    startProtection("claude-code", "shared-young", { base, env: { [PROTECTION_ENV]: shared.id } });
    const aliases = path.join(base, "aliases");
    for (const session of ["old", "flagged", "shared-old"]) age(path.join(aliases, aliasFile(session)), 100 * day);
    for (const root of [old, flagged, shared]) age(path.join(base, root.id, "state"), 100 * day);
    assert.equal(sweepProtection({ base, now, keepMs: 90 * day }), 3);
    assert.deepEqual(
      fs
        .readdirSync(base)
        .filter((n) => n.length === 36)
        .sort(),
      [flagged.id, young.id, shared.id].sort(),
    );
    assert.equal(sessionProtection("claude-code", "old", { base, env: {} }).root, null);
    assert.equal(sessionProtection("claude-code", "flagged", { base, env: {} }).protected, true);
    assert.equal(sessionProtection("claude-code", "shared-young", { base, env: {} }).root.id, shared.id);
    // Not again within the day.
    fs.rmSync(path.join(base, young.id), { recursive: true });
    assert.equal(sweepProtection({ base, now: now + day - 1, keepMs: 0 }), 0);
  });
}
