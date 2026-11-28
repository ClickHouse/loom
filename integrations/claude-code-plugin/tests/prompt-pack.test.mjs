import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  accept,
  codeLookup,
  lookupBody,
  namesDefinition,
  renderPack,
  searchBody,
  searchQuery,
  shouldAsk,
} from "../lib/prompt-pack.mjs";

const RES = {
  abstain: false,
  retrieval_confidence: 0.81,
  retrieval_risk: "low",
  results: [
    { path: "src/A.cpp", start_line: 10, end_line: 40, symbol: "DB::A::run", signature: "void run()" },
    { path: "src/B.cpp", start_line: 5, end_line: 9, symbol: "DB::B::go", signature: "" },
    { path: "src/C.cpp", start_line: 1, end_line: 3, symbol: "", signature: "" },
    { path: "src/D.cpp", start_line: 7, end_line: 8, symbol: "DB::D", signature: "" },
  ],
};

test("shouldAsk skips short prompts and slash commands", () => {
  assert.equal(shouldAsk("yes"), false);
  assert.equal(shouldAsk("/compact"), false);
  assert.equal(shouldAsk("where do we retry s3 uploads"), true);
});

test("accept follows the index's own abstain and risk label, or a named confidence", () => {
  assert.equal(accept(RES), true);
  assert.equal(accept({ ...RES, abstain: true }), false);
  // The label is the deployment's own band: a confidence the plugin would
  // call high is not sent when the index rates the answer a risk.
  for (const risk of ["medium", "high", "abstain", undefined])
    assert.equal(accept({ ...RES, retrieval_risk: risk }), false, String(risk));
  assert.equal(accept({ ...RES, retrieval_confidence: 0.3 }), true);
  // A threshold the caller names replaces the label.
  assert.equal(accept({ ...RES, retrieval_confidence: 0.45, retrieval_risk: "medium" }, 0.4), true);
  assert.equal(accept({ ...RES, retrieval_confidence: 0.3 }, 0.4), false);
  assert.equal(accept({ ...RES, results: [] }), false);
  assert.equal(accept(null), false);
});

const unit = (kind, path) => ({ path, start_line: 1, end_line: 9, kind });
const ASK = "where do we retry s3 uploads";

test("a search answer speaks only with a definition outside the tests", () => {
  for (const kind of ["function", "class_skeleton", "symbol"])
    assert.equal(namesDefinition({ results: [unit(kind, "src/io/retry.py")] }, ASK), true, kind);
  // Prose, configuration, data and import blocks name no place to edit.
  const prose = [
    unit("other", "CHANGES"),
    unit("other", "docs/contributing.rst"),
    unit("comment_block", ".github/PULL_REQUEST_TEMPLATE.md"),
    unit("file_header", "src/io/retry.py"),
    unit("other", "setup.py"),
  ];
  assert.equal(namesDefinition({ results: prose }, ASK), false);
  // One definition among them is enough: the block carries every returned pointer.
  assert.equal(namesDefinition({ results: [...prose, unit("function", "src/io/retry.py")] }, ASK), true);
  assert.equal(namesDefinition({ results: [] }, ASK), false);
  assert.equal(namesDefinition({}, ASK), false);
  assert.equal(namesDefinition(null, ASK), false);
  assert.equal(namesDefinition({ results: [{ path: "src/io/retry.py", start_line: 1 }] }, ASK), false);
});

test("a unit of a test file counts only when the prompt asks for tests", () => {
  const tests = [
    "tests/test_retry.py",
    "src/io/tests/retry.py",
    "pkg/retry_test.go",
    "web/retry.test.ts",
    "web/__tests__/retry.ts",
    "spec/retry_spec.rb",
    "src/RetryTest.java",
    "src/gtest_retry.cpp",
    "src/retry-test.cpp",
  ];
  for (const path of tests) {
    assert.equal(namesDefinition({ results: [unit("function", path)] }, ASK), false, path);
    assert.equal(namesDefinition({ results: [unit("function", path)] }, "add a test for the s3 retry"), true, path);
  }
  // A test the chunker reads as no definition (SQL, shell) is still what the prompt asked for.
  const sql = { results: [unit("other", "tests/queries/0_stateless/01234_retry.sql")] };
  assert.equal(namesDefinition(sql, "which stateless tests cover the s3 retry"), true);
  assert.equal(namesDefinition(sql, ASK), false);
  // Asking for tests does not make prose a pointer.
  assert.equal(namesDefinition({ results: [unit("other", "CHANGES")] }, "add a test for the s3 retry"), false);
  // A name that only contains the word is a source file.
  for (const path of ["src/contest.py", "src/latest/retry.py", "src/attestation.go", "src/testing_utils.py"])
    assert.equal(namesDefinition({ results: [unit("function", path)] }, ASK), true, path);
});

test("only the opening of a request asks for tests", () => {
  const onlyTests = { results: [unit("function", "tests/test_upload.py")] };
  const issue =
    "Reject an empty bucket name on upload. An upload with an empty bucket name is retried until the deadline " +
    "and then fails with a timeout. It should raise a ValueError before the first request. Run the relevant " +
    "tests before submitting.";
  assert.equal(namesDefinition(onlyTests, issue), false);
  assert.equal(namesDefinition(onlyTests, "why does test_empty_bucket fail"), true);
  assert.equal(namesDefinition(onlyTests, "Which pytest fixture builds the client?"), true);
  // The wrapped request is what is read, as for the search itself.
  assert.equal(namesDefinition(onlyTests, "<task>fix the bucket name check</task> Then run the tests."), false);
});

test("renderPack caps and deduplicates one answer without hiding later evidence", () => {
  const reply = { ...RES, results: [RES.results[0], ...RES.results] };
  const first = renderPack(reply, { cap: 3 });
  // The confidence says the index holds an answer, not that these pointers are it: not shown.
  assert.doesNotMatch(first.text, /confidence|0\.81/);
  assert.match(first.text, /- src\/A.cpp:10-40 DB::A::run — void run\(\)/);
  assert.equal(first.text.split("\n").length, 4);
  assert.equal(first.text.match(/src\/A.cpp/g).length, 1);
  // Candidates under a prefix the server knows as Loom's own words; nothing tells the model to stop looking.
  assert.match(
    first.text,
    /^Loom index pointers for this prompt, candidates: Read a line range to check one, search if none fits:\n/,
  );
  assert.doesNotMatch(first.text, /do not|search again/i);
  assert.equal(
    renderPack(reply, { cap: 1, header: "Callers:" }).text,
    "Callers:\n- src/A.cpp:10-40 DB::A::run — void run()",
  );
  assert.doesNotMatch(first.text, /src\/D.cpp/);
  const changed = structuredClone(reply);
  changed.results[0].signature = "void run(bool strict)";
  assert.match(renderPack(changed).text, /void run\(bool strict\)/);
});

test("shared qualification skips self-contained tasks while keeping memory and mixed questions", () => {
  for (const prompt of [
    "Find the exact error string 'invalid record' locally.",
    "Review my uncommitted changes in parser.py.",
    "<issue>Use only the supplied excerpt. What is its return value?</issue>",
    "Return only this text in uppercase: ready for review",
  ])
    assert.equal(shouldAsk(prompt), false, prompt);
  for (const prompt of [
    "What did we decide about record prefixes?",
    "Explain exact string matching in the parser and its callers.",
    "How does the parser handle tracked and untracked files?",
  ])
    assert.equal(shouldAsk(prompt), true, prompt);
});

test("typed selection stays conservative and refuses secret-bearing identifiers", () => {
  const repo = { org: "o", namespace: "code-x" };
  assert.equal(codeLookup("Where is API_TOKEN defined?", "API_TOKEN"), null);
  assert.equal(lookupBody(repo, { op: "code.callers", name: "API_TOKEN" }, { token: "API_TOKEN" }), null);
  assert.equal(lookupBody(repo, { op: "code.callers", name: "Parser.parse; secret" }), null);
  for (const prompt of [
    "Can you explain where the parser is defined and why?",
    "Which callers use a parser when a record is incomplete?",
    "Who calls Parser.parse-record in this checkout?",
    "Who calls the parser in this module?",
    "Which callers of this function can you establish?",
    "Explain exact string matching in the parser and its callers.",
  ])
    assert.equal(codeLookup(prompt).op, "code.search", prompt);
  assert.equal(codeLookup("What did we decide about record prefixes?"), null);
});

test("the index is asked about the request, not about how to answer it", () => {
  const prompt =
    "Below is a question about the repository in the current directory. Find the source files " +
    "that answer it. Do not edit any file and do not run tests or builds.\n\n" +
    'When you are done, end your reply with one line holding a JSON list of at most 3 paths, for example ["src/a.cpp"].\n' +
    "<question>\nTables with ENGINE = Alias don't get parallel replicas reads. What do I need to change?\n</question>";
  assert.equal(
    searchQuery(prompt),
    "Tables with ENGINE = Alias don't get parallel replicas reads. What do I need to change?",
  );
  const plain = "where is the merge selector decided? Do not edit anything.";
  assert.equal(searchQuery(plain), "where is the merge selector decided?");
  assert.equal(searchQuery("why is FINAL slow on ReplacingMergeTree"), "why is FINAL slow on ReplacingMergeTree");
  assert.equal(
    searchQuery("<task>\n\n  why does the merge selector skip small parts?  \n\n</task>"),
    "why does the merge selector skip small parts?",
  );
  // Trimmed, the body is shorter than MIN_PROMPT_CHARS, so the whole prompt is searched.
  assert.equal(
    searchQuery("<task>" + " ".repeat(12) + "fix it</task> in the merge selector code"),
    "<task> fix it</task> in the merge selector code",
  );
  const task = "why does the merge selector skip parts?";
  assert.equal(searchQuery(`<question> see <question> below <task>${task}</task>`), task, "an unclosed tag is skipped");
  assert.equal(searchQuery(`<Task>${task}</TASK>`), task, "tags pair across case");
  assert.equal(
    searchQuery(`<task>x <task>${task}</task> and more</task>`),
    `x <task>${task}`,
    "the first open tag pairs with the nearest close",
  );
});

test("a wrapper tag followed by a long whitespace run and no close tag is matched in linear time", () => {
  const prompt = "please look at this <task>" + " ".repeat(2000) + "why";
  const start = performance.now();
  shouldAsk(prompt);
  searchQuery(prompt);
  assert.ok(performance.now() - start < 500, "the wrapper match backtracks over the whitespace run");
});

test("a question about a change in history gets no code pointers", () => {
  for (const q of [
    "Which change made HTTP clients get 403 instead of 500 for ACCESS_DENIED?",
    "When did FINAL queries stop using the lazy plan?",
    "since which release does use_partition_pruning also disable the minmax condition?",
    "<question>What PR introduced the S3 schema check?</question>",
  ]) {
    assert.equal(shouldAsk(q), false, q);
  }
  for (const q of [
    "how is an API token authenticated on the chat routes?",
    "where is max_threads applied to the pipeline",
  ]) {
    assert.equal(shouldAsk(q), true, q);
  }
});

test("searchBody sends the prompt redacted: code.search keeps its query in code_search_trace", () => {
  const body = searchBody({ org: "o", namespace: "code-x" }, "why does login fail with password=hunter2 here", {
    topK: 2,
    token: "",
  });
  assert.equal(body.query, "why does login fail with password=[redacted] here");
  assert.equal(body.top_k, 2);
  assert.equal(body.namespace, "code-x");
  assert.equal(body.include_lessons, false); // the hook renders pointers only
});
