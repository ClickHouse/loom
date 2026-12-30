import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  INSTRUCTION_FILE_PATTERNS,
  PATH_RE_SOURCE,
  PLACEHOLDER_CHARS_SOURCE,
  PLACEHOLDER_PARTS,
  SYMBOL_RE_SOURCE,
  VERSIONISH_SOURCE,
  checkPaste,
  checkRepository,
  extractRefs,
  findInstructionFiles,
  isInstructionFile,
  lintText,
  parseRepoInput,
  omittedLine,
  reportMarkdown,
  summaryLine,
  suggestPaths,
} from "../lib/instructions-lint.mjs";

const fixture = JSON.parse(readFileSync(new URL("../lib/instructions-lint-fixture.json", import.meta.url), "utf8"));

const commit = "a".repeat(40);
const treeUrl = `https://api.github.com/repos/acme/widgets/git/trees/${commit}?recursive=1`;

function asRef(ref) {
  return { kind: ref.kind, value: ref.value, line: ref.line, in_code_block: ref.inCodeBlock };
}

test("the port uses the Python check's patterns", () => {
  assert.deepEqual(INSTRUCTION_FILE_PATTERNS, fixture.instruction_file_patterns);
  assert.equal(PATH_RE_SOURCE, fixture.path_re);
  assert.equal(SYMBOL_RE_SOURCE, fixture.symbol_re);
  assert.deepEqual([...PLACEHOLDER_PARTS].sort(), fixture.placeholder_parts);
  assert.equal(PLACEHOLDER_CHARS_SOURCE, fixture.placeholder_chars);
  assert.equal(VERSIONISH_SOURCE, fixture.versionish);
  assert.equal(fixture.source, "server/code/app/index/instructions_lint.py");
});

test("path scan and instruction file patterns match the Python check", () => {
  for (const row of fixture.cases) {
    if (row.op === "is_instruction_file") {
      assert.equal(isInstructionFile(row.path), row.expect, row.path);
    } else if (row.op === "find_instruction_files") {
      assert.deepEqual(findInstructionFiles(row.tree), row.expect);
    } else if (row.op === "extract_refs") {
      assert.deepEqual(extractRefs(row.text, row.symbols).map(asRef), row.expect, row.text.slice(0, 40));
    } else if (row.op === "lint_text") {
      const symbols = row.symbol_exists ?? null;
      const got = lintText(row.path, row.text, row.tree, symbols);
      assert.deepEqual(
        { refs: got.refs, stale: got.stale.map((item) => ({ ...asRef(item), suggestions: item.suggestions })) },
        row.expect,
        row.path,
      );
    } else if (row.op === "suggest_paths") {
      assert.deepEqual(suggestPaths(row.missing, row.tree, row.limit), row.expect);
    } else {
      assert.fail(row.op);
    }
  }
});

test("a repository URL is owner, name, and an optional branch", () => {
  assert.deepEqual(parseRepoInput("https://github.com/ClickHouse/loom"), {
    owner: "ClickHouse",
    repo: "loom",
    branch: "",
  });
  assert.deepEqual(parseRepoInput("https://github.com/ClickHouse/loom.git/"), {
    owner: "ClickHouse",
    repo: "loom",
    branch: "",
  });
  assert.deepEqual(parseRepoInput("ClickHouse/loom"), { owner: "ClickHouse", repo: "loom", branch: "" });
  assert.deepEqual(parseRepoInput("https://github.com/ClickHouse/loom/tree/release/1.2"), {
    owner: "ClickHouse",
    repo: "loom",
    branch: "release/1.2",
  });
  assert.equal(typeof parseRepoInput("https://gitlab.com/a/b").error, "string");
  assert.equal(typeof parseRepoInput("https://github.com/ClickHouse/loom/blob/main/CLAUDE.md").error, "string");
  assert.equal(typeof parseRepoInput("git@github.com:ClickHouse/loom.git").error, "string");
  assert.equal(typeof parseRepoInput("").error, "string");
});

test("a directory after the branch is not part of the branch name", async () => {
  const fetches = [];
  const result = await checkRepository("https://github.com/acme/widgets/tree/main/docs", {
    fetch: async (url) => {
      const href = String(url);
      fetches.push(href);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.includes("/commits?sha=main%2Fdocs")) return jsonResponse(404, { message: "Not Found" });
      if (href.endsWith("/commits?sha=main&per_page=1")) return jsonResponse(200, [{ sha: commit }]);
      if (href === treeUrl) {
        return jsonResponse(200, {
          truncated: false,
          tree: [
            { path: "CLAUDE.md", type: "blob", mode: "100644" },
            { path: "docs/guide.md", type: "blob", mode: "100644" },
          ],
        });
      }
      if (href.endsWith("/CLAUDE.md")) return textResponse("# Notes\n");
      throw new Error(`unexpected fetch ${href}`);
    },
  });
  assert.equal(result.ok, true);
  assert.equal(result.report.branch, "main");
  assert.equal(fetches.filter((href) => href.includes("/commits?")).length, 2);
  assert.deepEqual(fetches.slice(-2), [treeUrl, `https://raw.githubusercontent.com/acme/widgets/${commit}/CLAUDE.md`]);
});

test("a branch that contains a slash is requested whole before a shorter prefix", async () => {
  const refs = [];
  const result = await checkRepository("https://github.com/acme/widgets/tree/release/1.2", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.includes("/commits?")) {
        refs.push(href);
        return jsonResponse(200, [{ sha: commit }]);
      }
      if (href === treeUrl) {
        return jsonResponse(200, {
          truncated: false,
          tree: [{ path: "CLAUDE.md", type: "blob", mode: "100644" }],
        });
      }
      if (href.includes("raw.githubusercontent.com")) return textResponse("# Notes\n");
      throw new Error(`unexpected fetch ${href}`);
    },
  });
  assert.equal(result.ok, true);
  assert.equal(result.report.branch, "release/1.2");
  assert.deepEqual(refs, ["https://api.github.com/repos/acme/widgets/commits?sha=release%2F1.2&per_page=1"]);
});

test("a tree reply that cannot be read is an error, and an abort is not a result", async () => {
  for (const malformed of [{}, { tree: null }, { tree: "no files" }]) {
    const result = await checkRepository("acme/widgets", {
      fetch: async (url) => {
        if (url.endsWith("/repos/acme/widgets")) return jsonResponse(200, { default_branch: "main" });
        if (url.includes("/commits?")) return jsonResponse(200, [{ sha: commit }]);
        return jsonResponse(200, malformed);
      },
    });
    assert.equal(result.ok, false);
    assert.equal(result.kind, "github");
  }

  const unread = await checkRepository("acme/widgets", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.includes("/commits?")) return jsonResponse(200, [{ sha: commit }]);
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        json: async () => {
          throw new SyntaxError("not json");
        },
      };
    },
  });
  assert.equal(unread.ok, false);
  assert.equal(unread.kind, "github");

  const controller = new AbortController();
  await assert.rejects(
    checkRepository("acme/widgets", {
      signal: controller.signal,
      fetch: async (url) => {
        const href = String(url);
        if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
        if (href.includes("/commits?")) return jsonResponse(200, [{ sha: commit }]);
        return {
          ok: true,
          status: 200,
          headers: { get: () => null },
          json: async () => {
            controller.abort();
            throw new Error("aborted");
          },
        };
      },
    }),
  );
});

test("a timeout while a GitHub body is read is a timeout", async () => {
  const timedOut = () => Object.assign(new Error("timed out"), { name: "TimeoutError" });
  const tree = await checkRepository("acme/widgets", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.endsWith("/commits?sha=main&per_page=1")) return jsonResponse(200, [{ sha: commit }]);
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        json: async () => {
          throw timedOut();
        },
      };
    },
  });
  assert.equal(tree.ok, false);
  assert.equal(tree.kind, "timeout");

  const raw = await checkRepository("acme/widgets", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.endsWith("/commits?sha=main&per_page=1")) return jsonResponse(200, [{ sha: commit }]);
      if (href.includes("/git/trees/")) {
        return jsonResponse(200, {
          truncated: false,
          tree: [{ path: "CLAUDE.md", type: "blob", mode: "100644" }],
        });
      }
      return {
        ok: true,
        status: 200,
        headers: { get: () => null },
        body: {
          getReader: () => ({
            read: async () => {
              throw Object.assign(new Error("aborted"), { name: "AbortError" });
            },
            cancel: async () => {},
          }),
        },
      };
    },
  });
  assert.equal(raw.ok, false);
  assert.equal(raw.kind, "timeout");
});

test("a missing slash branch is not replaced by a shorter branch", async () => {
  const result = await checkRepository("https://github.com/acme/widgets/tree/release/1.2", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.includes("/commits?sha=release%2F1.2")) return jsonResponse(404, { message: "Not Found" });
      if (href.includes("/commits?sha=release&")) return jsonResponse(200, [{ sha: commit }]);
      if (href === treeUrl) {
        return jsonResponse(200, {
          truncated: false,
          tree: [{ path: "CLAUDE.md", type: "blob", mode: "100644" }],
        });
      }
      throw new Error(`unexpected fetch ${href}`);
    },
  });
  assert.equal(result.ok, false);
  assert.equal(result.kind, "missing");
  assert.equal(result.message, "That branch was found. The rest of the URL is not in its tree.");
});

test("a branch that does not exist says so", async () => {
  const result = await checkRepository("https://github.com/acme/widgets/tree/missing", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.includes("/commits?sha=missing")) return jsonResponse(404, { message: "Not Found" });
      throw new Error(`unexpected fetch ${href}`);
    },
  });
  assert.equal(result.ok, false);
  assert.equal(result.message, "That branch was not found on this repository.");
});

test("the longest real branch is kept when the extra path is missing", async () => {
  const refs = [];
  const result = await checkRepository("https://github.com/acme/widgets/tree/release/1.2/docs", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.includes("/commits?")) {
        refs.push(href);
        if (href.includes("sha=release%2F1.2%2Fdocs&")) return jsonResponse(404, { message: "Not Found" });
        if (href.includes("sha=release%2F1.2&")) return jsonResponse(200, [{ sha: commit }]);
        if (href.includes("sha=release&")) return jsonResponse(200, [{ sha: "b".repeat(40) }]);
      }
      if (href === treeUrl) return jsonResponse(200, { tree: [{ path: "CLAUDE.md", type: "blob" }] });
      if (href.includes("/git/trees/b"))
        return jsonResponse(200, { tree: [{ path: "1.2/docs/guide.md", type: "blob" }] });
      throw new Error(`unexpected fetch ${href}`);
    },
  });
  assert.equal(result.ok, false);
  assert.equal(result.kind, "missing");
  assert.equal(result.message, "That branch was found. The rest of the URL is not in its tree.");
  assert.deepEqual(refs, [
    "https://api.github.com/repos/acme/widgets/commits?sha=release%2F1.2%2Fdocs&per_page=1",
    "https://api.github.com/repos/acme/widgets/commits?sha=release%2F1.2&per_page=1",
  ]);
});

function jsonResponse(status, body, headers = {}) {
  const lowered = Object.fromEntries(Object.entries(headers).map(([key, value]) => [key.toLowerCase(), value]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => lowered[name.toLowerCase()] ?? null },
    json: async () => body,
    text: async () => "",
  };
}

function textResponse(text, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => null },
    text: async () => text,
  };
}

test("a stale path, a long CLAUDE.md, and one repeated line are the only findings", async () => {
  const repeated = "Always run the focused tests before you push a change.";
  const claude = [
    repeated,
    ...Array.from({ length: 248 }, (_, index) => `note ${index + 2} stays local`),
    "See src/missing.py before you edit the helper.",
  ].join("\n");
  assert.equal(claude.split("\n").length, 250);
  const agents = `${repeated}\nRead src/real.py. Write logs to output/build.log.\n`;
  const tree = [
    { path: "CLAUDE.md", type: "blob", mode: "100644" },
    { path: "AGENTS.md", type: "blob", mode: "100644" },
    { path: "src/real.py", type: "blob", mode: "100644" },
    { path: "README.md", type: "blob", mode: "100644" },
  ];
  const result = await checkRepository("acme/widgets", {
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { private: false, default_branch: "main" });
      if (href.endsWith("/commits?sha=main&per_page=1")) return jsonResponse(200, [{ sha: commit }]);
      if (href === treeUrl) {
        return jsonResponse(200, { truncated: false, tree });
      }
      if (href.endsWith("/CLAUDE.md")) return textResponse(claude);
      if (href.endsWith("/AGENTS.md")) return textResponse(agents);
      throw new Error(`unexpected fetch ${href}`);
    },
  });
  assert.equal(result.ok, true);
  const { report } = result;
  assert.equal(report.summary.files, 2);
  assert.equal(report.summary.missingPaths, 1);
  assert.equal(report.summary.overLines, 1);
  assert.equal(report.summary.duplicatedLines, 1);
  const claudeReport = report.files.find((file) => file.path === "CLAUDE.md");
  const agentsReport = report.files.find((file) => file.path === "AGENTS.md");
  assert.equal(claudeReport.lines, 250);
  assert.equal(claudeReport.overGuidance, true);
  assert.deepEqual(
    claudeReport.missing.map((finding) => finding.value),
    ["src/missing.py"],
  );
  assert.equal(claudeReport.missing[0].line, 250);
  assert.equal(agentsReport.overGuidance, false);
  assert.deepEqual(agentsReport.missing, []);
  assert.equal(report.duplicates.length, 1);
  assert.equal(report.duplicates[0].text, repeated);
  assert.deepEqual(report.duplicates[0].files, ["AGENTS.md", "CLAUDE.md"]);
  const markdown = reportMarkdown(report);
  assert.match(markdown, /src\/missing\.py/);
  assert.match(markdown, /250 lines/);
  assert.match(markdown, /No missing paths found/);
  assert.match(markdown, /target under 200 lines/);
  assert.match(markdown, /Always run the focused tests/);
  assert.match(markdown, /flags that lesson when the code changes/);
  assert.equal(markdown.split("`src/missing.py` no longer exists").length - 1, 1);
});

test("a cut-off tree is not checked, and a used-up rate limit names the reset", async () => {
  const fetches = [];
  const truncated = await checkRepository("acme/widgets", {
    fetch: async (url) => {
      fetches.push(String(url));
      if (String(url).endsWith("/repos/acme/widgets")) return jsonResponse(200, { default_branch: "main" });
      if (String(url).includes("/commits?")) return jsonResponse(200, [{ sha: commit }]);
      return jsonResponse(200, { truncated: true, tree: [{ path: "CLAUDE.md", type: "blob" }] });
    },
  });
  assert.equal(truncated.ok, false);
  assert.equal(truncated.kind, "truncated");
  assert.equal(
    fetches.some((url) => url.includes("raw.githubusercontent.com")),
    false,
  );

  const limited = await checkRepository("acme/widgets", {
    fetch: async () =>
      jsonResponse(
        403,
        { message: "API rate limit exceeded" },
        { "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1700000000" },
      ),
  });
  assert.equal(limited.kind, "rate_limit");
  assert.equal(limited.reset, 1700000000);
});

test("root instruction files are read before nested ones", async () => {
  const nested = Array.from({ length: 20 }, (_, index) => `.claude/skills/skill-${index}/SKILL.md`);
  const result = await checkRepository("acme/widgets", {
    maxFiles: 2,
    fetch: async (url) => {
      const href = String(url);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { default_branch: "main" });
      if (href.endsWith("/commits?sha=main&per_page=1")) return jsonResponse(200, [{ sha: commit }]);
      if (href === treeUrl) {
        return jsonResponse(200, {
          tree: [
            ...nested.map((path) => ({ path, type: "blob" })),
            { path: "CLAUDE.md", type: "blob" },
            { path: "src/app.py", type: "blob" },
          ],
        });
      }
      return textResponse("# Notes\n");
    },
  });
  assert.equal(result.ok, true);
  assert.deepEqual(
    result.report.files.map((file) => file.path),
    ["CLAUDE.md", ".claude/skills/skill-0/SKILL.md"],
  );
});

test("a private or missing repository is one message, and extra files stay unread", async () => {
  const missing = await checkRepository("acme/missing", {
    fetch: async () => jsonResponse(404, { message: "Not Found" }),
  });
  assert.equal(missing.kind, "missing");
  assert.match(missing.message, /missing or private/);

  const fetched = [];
  const capped = await checkRepository("acme/widgets", {
    maxFiles: 1,
    fetch: async (url) => {
      const href = String(url);
      fetched.push(href);
      if (href.endsWith("/repos/acme/widgets")) return jsonResponse(200, { default_branch: "main" });
      if (href.endsWith("/commits?sha=main&per_page=1")) return jsonResponse(200, [{ sha: commit }]);
      if (href === treeUrl) {
        return jsonResponse(200, {
          truncated: false,
          tree: [
            { path: "AGENTS.md", type: "blob", mode: "100644" },
            { path: "CLAUDE.md", type: "blob", mode: "100644" },
            { path: "src/real.py", type: "blob", mode: "100644" },
          ],
        });
      }
      return textResponse("See src/missing.py in this short file.\n");
    },
  });
  assert.equal(capped.ok, true);
  assert.deepEqual(
    capped.report.files.map((file) => file.path),
    ["AGENTS.md"],
  );
  assert.deepEqual(capped.report.omitted, ["CLAUDE.md"]);
  assert.equal(omittedLine(1), "1 more instruction file was not read. This check reads 20 files.");
  assert.equal(reportMarkdown(capped.report).includes(omittedLine(1)), true);
  assert.equal(omittedLine(2), "2 more instruction files were not read. This check reads 20 files.");
  assert.equal(
    fetched.some((url) => url.endsWith("/CLAUDE.md")),
    false,
  );
});

test("pasting one file checks length and repeated lines, not paths", () => {
  const repeated = "Always run the focused tests before you push a change.";
  const text = `${repeated}\nSee src/missing.py before you edit the helper.\n${repeated}\n`;
  const result = checkPaste(text, "CLAUDE.md");
  assert.equal(result.report.pathsUnchecked, true);
  assert.equal(result.report.summary.missingPaths, 0);
  assert.equal(result.report.files[0].missing.length, 0);
  assert.equal(result.report.files[0].overGuidance, false);
  assert.equal(result.report.duplicates.length, 1);
  assert.equal(result.report.duplicates[0].count, 2);
  assert.equal(summaryLine(result.report.summary, true), "1 file, 0 files over 200 lines, 1 duplicated line");
  const markdown = reportMarkdown(result.report);
  assert.equal(markdown.includes("no longer exists"), false);
  assert.equal(markdown.includes("No missing paths found"), false);
  assert.match(markdown, /Path checks need the repository tree/);

  const long = Array.from({ length: 201 }, () => "a line of notes").join("\n");
  const claude = checkPaste(long, "CLAUDE.md");
  assert.equal(claude.report.summary.overLines, 1);
  assert.equal(claude.report.files[0].overGuidance, true);
  const other = checkPaste(long, "AGENTS.md");
  assert.equal(other.report.summary.overLines, 1);
  assert.equal(other.report.files[0].overGuidance, false);
  assert.match(reportMarkdown(other.report), /201 lines\. The 200 line guidance is for CLAUDE\.md\./);
  assert.equal(reportMarkdown(other.report).includes("target under 200 lines"), false);
});

test("a line with several stale paths appears once in the report", async () => {
  const line = "Read src/missing.py and src/other.py";
  const result = await checkRepository("acme/widgets", {
    fetch: async (url) => {
      if (url.endsWith("/repos/acme/widgets")) return jsonResponse(200, { default_branch: "main" });
      if (url.includes("/commits?")) return jsonResponse(200, [{ sha: commit }]);
      if (url.includes("/git/trees/")) {
        return jsonResponse(200, {
          tree: [
            { path: "AGENTS.md", type: "blob" },
            { path: "src/real.py", type: "blob" },
          ],
        });
      }
      return textResponse(line);
    },
  });
  assert.equal(result.report.summary.missingPaths, 2);
  assert.equal(reportMarkdown(result.report).split(line).length - 1, 1);
});
