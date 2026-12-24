// What a failed shell command failed with: the program and subcommand, the search text, and
// what a record has to name (lib/error-signature.mjs).
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { OUTPUT_CHARS, QUERY_CHARS, errorAsk, failedCommand, namesToken } from "../lib/error-signature.mjs";

/** A failed Bash call as Claude Code reports it. */
const failed = (command, output, more = {}) =>
  errorAsk({ tool_name: "Bash", tool_input: { command }, error: `Exit code 1\n${output}`, ...more });
const tokens = (ask) => ask.tokens.map(({ kind, text }) => `${kind} ${text}`);
const cause = (command, lines) => Object.values(failedCommand(command, lines)).filter(Boolean).join(" ");
const IN_USE = "Error: listen EADDRINUSE: address already in use :::3000";

test("only the program and its subcommand are a cause, never an operand", () => {
  for (const [command, want] of [
    ["npm --prefix frontend run build", "npm run build"],
    ["kubectl -n prod get pods", "kubectl get"],
    ["docker run --rm acme-image", "docker"],
    ["docker compose -f dev.yml up -d", "docker compose up"],
    ["make -C server test", "make test"],
    ["make -j 4 test", "make test"],
    ["make -j$(nproc) test", "make test"],
    ["make -j test", "make test"],
    ["kubectl exec db-0 -- psql", "kubectl"],
    ["(cd web && npm run build)", "npm run build"],
    ["sudo make install", "make install"],
    ["timeout 60 make test", "make test"],
    ["git -C ../api push", "git push"],
    ['bash -c "curl https://api.acme.com"', "bash"],
    ["bash scripts/dev/up.sh --token abc", "up.sh"],
    ["python3.12 -m app.cli load customers", "app.cli"],
    ["CI=1 npx vite build --base /secret", "vite"],
    ["systemctl --user restart acme", "systemctl"],
    ["cat orders.csv | python load.py 2>&1 | tail -5", "load.py"],
    // What a substitution, a here-document or a comment holds is no program.
    ["VERSION=$(cat customers.txt | head -1) make release", "make release"],
    ["python3 - <<'PY'\nimport app\ncustomers\nPY", "python3"],
    ["make test # then; customers", "make test"],
    ["git commit -m \"$(cat <<'E'\ncustomers\nE\n)\"", ""],
    // An escaped quote or separator ends nothing; such a command is not read.
    ['docker exec db psql -c "SELECT 1 AS \\"x; customers y\\""', ""],
    ["python load.py a\\;customers", ""],
    // A shell block's words are none either.
    ["for f in a b; do make check; done", "make check"],
    ["if [ -f x ]; then make test; fi", "make test"],
    ["make test || exit 1", "make test"],
  ]) {
    assert.equal(cause(command), want, command);
  }
});

test("of a list the part after the last `;` failed, and of parts joined by `&&` the one the output names", () => {
  assert.equal(cause("make up; make test"), "make test");
  assert.equal(cause("make up && make test", ["make: *** [Makefile:12: up] Error 1"]), "make up");
  assert.equal(cause("make up && make test"), "make");
  assert.equal(cause("make up && npm test"), "");
  assert.equal(cause("cd web && export CI=1 && npm test"), "npm test");
});

test("a failure is looked up only for an environment error that names something", () => {
  assert.equal(failed("make test", 'x "returns error 404 for an unknown id"\nmake: *** [test] Error 137'), null);
  assert.equal(failed("pytest tests", "E       assert 12 == 13\nFAILED tests/test_a.py::test_b"), null);
  assert.equal(
    failed("mypy server", 'app.py:1204: error: Incompatible types in assignment (expression has "int")'),
    null,
  );
  assert.equal(failed("pytest tests", ""), null);
  // A program alone names too much.
  assert.equal(failed("pytest", "OSError: [Errno 98] Address already in use"), null);
  assert.equal(failed("npm start", IN_USE, { is_interrupt: true }), null);
  assert.equal(failed("rg -n 'address already in use' docs", IN_USE), null, "a command that only reads");
  assert.equal(failed('node "$P/bin/loom-runs.mjs"', IN_USE), null, "the plugin's own listing");
  assert.equal(errorAsk({ tool_name: "Bash", error: IN_USE }), null);
});

test("what an error names: its port, package, variable or code; with none of them, the command and the error", () => {
  for (const [command, output, want] of [
    ["npm start", IN_USE, ["port 3000"]],
    ["go run .", "listen tcp :8080: bind: address already in use", ["port 8080"]],
    ["docker compose up", "Bind for 0.0.0.0:5432 failed: port is already allocated", ["port 5432"]],
    ["uvicorn app:app", "bind on address ('::1', 7777, 0, 0): address already in use", ["port 7777"]],
    ["node a.js", "Error: connect ECONNREFUSED ::1:5432", ["port 5432"]],
    ["java -jar a.jar", "Connection refused: localhost/0:0:0:0:0:0:0:1:5432", ["port 5432"]],
    ["go run .", "dial tcp [2001:db8:0:1234::5678]:5432: connect: connection refused", ["port 5432"]],
    ["celery worker", "Cannot connect to redis://localhost:6379/0: refused", ["port 6379"]],
    ["npm run build", "sh: 1: vite: not found", ["package vite"]],
    ["jq . a.json", "zsh: command not found: jq", ["package jq"]],
    ["make gen", "make: protoc: Command not found", ["package protoc"]],
    ["docker run x", 'exec: "report": executable file not found in $PATH: unknown.', ["package report"]],
    ["node a.js", "Error: Cannot find module '@acme/config'", ["package @acme/config"]],
    ["node a.mjs", "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'esbuild'", ["package esbuild"]],
    // The code beside a package names the class of the error.
    ["npx tsc", "a.ts(3,2): error TS2307: Cannot find module '@acme/ui' or its types.", ["package @acme/ui"]],
    ["npx tsc", "a.ts(3,2): error TS2307: Cannot find module './theme.css' or its types.", ["error code TS2307"]],
    ["./up.sh", "./up.sh: line 3: DEPLOY_ENV: unbound variable", ["variable DEPLOY_ENV"]],
    ["npm start", "Error: Missing required environment variable: DATABASE_URL", ["variable DATABASE_URL"]],
    ["psql -f a.sql", "ERROR: relation exists (SQLSTATE 42P07)", ["error code 42P07"]],
    ["kubectl get pods", "E1102 10:11:02 connect: connection refused", ["command kubectl get"]],
    ["git push", "git@acme.dev: Permission denied (publickey).", ["command git push"]],
  ]) {
    assert.deepEqual(tokens(failed(command, output)), want, output);
  }
});

test("a chained traceback is searched by its three error lines, the port on the last one", () => {
  const output = [
    "E   NewConnectionError: Connection refused",
    "tests/test_store.py:31: in connect",
    "E   MaxRetryError: Connection refused",
    "E   OperationalError: Connection refused (host='localhost', port=9000)",
    "E   OperationalError: Connection refused again",
  ].join("\n");
  const ask = failed("make test-unit", output);
  assert.equal(
    ask.query,
    "make test-unit\nE   NewConnectionError: Connection refused\nE   MaxRetryError: Connection refused\n" +
      "E   OperationalError: Connection refused (host='localhost', port=9000)",
  );
  assert.deepEqual([ask.cause, tokens(ask)], ["make test-unit", ["port 9000"]]);
  assert.deepEqual(tokens(failed("pytest", output)), ["port 9000"]);
});

test("one failure has one signature, whatever its lines, paths and ids; another port is another failure", () => {
  const at = (path, line, id, port = 5432) =>
    failed("npm test", `${path}:${line}: [${id}] connect ECONNREFUSED 127.0.0.1:${port}`).signature;
  const first = at("/home/dev/app/a.ts", 12, "3f2a9c1b");
  assert.match(first, /^[0-9a-f]{12}$/);
  assert.equal(at("/srv/ci/build-7/src/b.ts", 340, "00c4e5f6"), first);
  assert.notEqual(at("/home/dev/app/a.ts", 12, "3f2a9c1b", 6379), first);
  assert.notEqual(failed("npm start", "a.ts:12: [x] connect ECONNREFUSED 127.0.0.1:5432").signature, first);
  const bound = (port) =>
    failed("make serve", `error while attempting to bind on address ('127.0.0.1', ${port}): address already in use`);
  assert.notEqual(bound(7777).signature, bound(8888).signature);
});

test("a line, a column, a process id or a date is no port, so it makes no other failure", () => {
  const chrome = (ids) => `[${ids}/101010.123:ERROR:bus.cc(407)] Failed to connect to the bus: /run/dbus/socket`;
  for (const [one, other] of [
    [chrome("1234:1234:1102"), chrome("4194300:4242:1103")],
    [
      "src/net.hpp:1204: fatal error: db.h: No such file or directory",
      "src/net.hpp:1310: fatal error: db.h: No such file or directory",
    ],
    ["dist/a.js:1:48213: connect ECONNREFUSED /run/db.sock", "dist/a.js:1:51877: connect ECONNREFUSED /run/db.sock"],
    ["dist/a.css:1:48213: No such file or directory", "dist/a.css:1:51877: No such file or directory"],
  ]) {
    const asks = [one, other].map((line) => failed("make test", line));
    assert.deepEqual(asks.map(tokens), [["command make test"], ["command make test"]], one);
    assert.equal(asks[0].signature, asks[1].signature, one);
  }
});

test("the end of the output is read, without colours, and what is sent holds no secret", () => {
  const old = `Error: Port 1111 is already in use\n${"x ".repeat(5000)}`;
  assert.ok(old.length > OUTPUT_CHARS);
  const ask = failed("npm run dev", `${old}\n\u001b[31mError: Port 5173 is already in use\u001b[39m`);
  assert.deepEqual([ask.query, tokens(ask)], ["npm run dev\nError: Port 5173 is already in use", ["port 5173"]]);
  const secret = failed("npm start", `password=hunter2hunter2 connection refused 127.0.0.1:5432 ${"y ".repeat(400)}`);
  assert.match(secret.query, /password=\[redacted\] connection refused/);
  assert.ok(secret.query.length <= QUERY_CHARS);
});

test("a text names a port, a package or a command as a word of its own, and as what it is", () => {
  const port = (text) => ({ kind: "port", text });
  const pack = (text) => ({ kind: "package", text });
  const denied = { kind: "command", text: "make test", error: /permission denied/i };
  for (const [token, text, want] of [
    [port("9000"), "ClickHouse is on 9000: run make ch-up", true],
    [port("9000"), "mapped as 9000:9000", true],
    [port("9000"), "order 19000 and 9000-9010", false],
    [port("2024"), "reviewed in 2024", false],
    [port("2024"), "the relay is on localhost:2024", true],
    [port("22"), "the job runs 22 tests", false],
    [port("22"), "the host left port 22", true],
    [pack("yaml"), "to install it, edit values.yaml", false],
    [pack("yaml"), "`yaml` is in the scripts extra", true],
    [pack("yaml"), "`yaml` dumps keep the key order", false],
    [pack("yaml"), "run pip install -U yaml", true],
    [pack("vite"), "install it with the plugins of `vite.config.ts`", false],
    [pack("golangci-lint"), "golangci-lint is installed by make tools", true],
    [pack("golangci-lint"), "golangci-lint runs with the default linters", false],
    [{ kind: "variable", text: "DB_HOST" }, "source env.sh, it sets $DB_HOST", true],
    [{ kind: "variable", text: "DB_HOST" }, "OLD_DB_HOST is unused", false],
    [denied, "make test says permission denied on a fresh clone", true],
    [denied, "make test-unit says permission denied", false],
    [denied, "make test:unit says permission denied", false],
    [denied, "make test takes two minutes", false],
  ]) {
    assert.equal(namesToken(text, token), want, `${token.text}: ${text}`);
  }
});
