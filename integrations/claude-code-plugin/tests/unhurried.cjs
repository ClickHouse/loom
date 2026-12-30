// Loaded into a hook's processes (`UNHURRIED`, hook-sandbox.mjs), whose time limits then last
// 20 times as long: a test of what a hook sends asks nothing of the machine's speed. The clock
// the limits are read on goes slower, and git calls and waits of a second or more get longer.
const cp = require("node:child_process");
const TIMES = 20;
const now = Date.now;
const started = now();
Date.now = () => Math.round(started + (now() - started) / TIMES);
const { setTimeout: timer } = globalThis;
globalThis.setTimeout = (fn, ms, ...args) => timer(fn, ms >= 1000 ? TIMES * ms : ms, ...args);
const { timeout } = AbortSignal;
AbortSignal.timeout = (ms) => timeout.call(AbortSignal, TIMES * ms);
const { execFileSync } = cp;
cp.execFileSync = (file, args, options) =>
  execFileSync(file, args, options?.timeout ? { ...options, timeout: Math.ceil(TIMES * options.timeout) } : options);
require("node:module").syncBuiltinESMExports();
