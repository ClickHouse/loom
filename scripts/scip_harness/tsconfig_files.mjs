#!/usr/bin/env node
// Read the file set of every tsconfig of a checkout with the TypeScript
// compiler's own parser, so no other tier has to reimplement its include,
// exclude and extends semantics.
//
// Usage: tsconfig_files.mjs [--typescript <node_modules dir>] <checkout> <tsconfig>...
//
// One process reads all the configs: the caller passes every tsconfig it
// discovered, and gets one JSON object on stdout:
//
//   {"typescript": "<version>" | null,
//    "fallback":   "<why the compiler could not be read>" | null,
//    "configs":    [{"path": "<checkout-relative tsconfig>",
//                    "fileNames": ["<checkout-relative source file>", ...],
//                    "projectReferences": ["<checkout-relative project>", ...],
//                    "outputs": {"outDir": "<path>"?, "declarationDir": "<path>"?},
//                    "errors": ["<diagnostic>", ...]}]}
//
// A `fallback` is fatal for the whole run: node or the typescript package
// could not be found or loaded, and the caller must fall back to its own
// conservative reading of the tree. A per-config `errors` list is a config
// the compiler itself refused to parse; its fileNames stay empty.
//
// The typescript module is located as the TypeScript tier installs it: the
// `--typescript` directory (the toolchain or scip-typescript installation
// that ships it), else the checkout's own node_modules chain, else the
// installation this script was loaded from, else the global node_modules
// beside the running node binary.

import { createRequire } from "node:module";
import { realpathSync } from "node:fs";
import { dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

function loadTypeScript(checkout, typescriptDir) {
  // The compiler tier installs scip-typescript and its bundled typescript in
  // one node_modules; a checkout's own node_modules and the global install
  // beside the running node binary are the other places it lives.
  const dirs = [];
  if (typescriptDir) dirs.push(typescriptDir);
  if (process.env.SCIP_TS_ORACLE_TYPESCRIPT) dirs.push(process.env.SCIP_TS_ORACLE_TYPESCRIPT);
  dirs.push(checkout);
  dirs.push(dirname(fileURLToPath(import.meta.url)));
  dirs.push(resolve(dirname(realpathSync(process.execPath)), "..", "lib"));
  let lastError = null;
  const resolveFrom = (from) => {
    const require = createRequire(pathToFileURL(join(from, "probe.js")));
    return require.resolve("typescript", { paths: [from] });
  };
  for (const dir of dirs) {
    for (const from of [
      dir,
      join(dir, "@sourcegraph", "scip-typescript"),
      join(dir, "node_modules", "@sourcegraph", "scip-typescript"),
    ]) {
      try {
        const main = resolveFrom(from);
        return { ts: createRequire(pathToFileURL(join(checkout, "probe.js")))(main), error: null };
      } catch (error) {
        lastError = error;
      }
    }
  }
  return { ts: null, error: `typescript not found from ${lastError?.code || "any probe"}` };
}

function readConfig(ts, checkout, file) {
  const errors = [];
  const host = {
    ...ts.sys,
    onUnRecoverableConfigFileDiagnostic: (diagnostic) =>
      errors.push(ts.flattenDiagnosticMessageText(diagnostic.messageText, " ")),
  };
  const parsed = ts.getParsedCommandLineOfConfigFile(file, undefined, host);
  // The solution shape, read from the file as written: `files: []` with no
  // `include` of its own. `extends` never rewrites these two fields, so the
  // indexer's own walk reads them from this config alone.
  const raw = (ts.readConfigFile(file, ts.sys.readFile).config || {});
  const declaresNoFiles =
    (Array.isArray(raw.files) && raw.files.length === 0 && (raw.include === undefined || (Array.isArray(raw.include) && raw.include.length === 0))) ||
    (raw.files === undefined && Array.isArray(raw.include) && raw.include.length === 0);
  const rel = (path) => {
    const relPath = relative(checkout, path).split("\\").join("/");
    return isAbsolute(relPath) ? relPath : relPath === "" ? "." : relPath;
  };
  if (!parsed) {
    return {
      path: rel(file),
      fileNames: [],
      projectReferences: [],
      wildcardDirectories: [],
      declaresFiles: true,
      parsed: false,
      outputs: {},
      errors: errors.length ? errors : ["config could not be parsed"],
    };
  }
  const diagnostics = (parsed.errors || []).map((d) => ts.flattenDiagnosticMessageText(d.messageText, " "));
  const options = parsed.options || {};
  const outputs = {};
  for (const key of ["outDir", "declarationDir"]) {
    if (typeof options[key] === "string") outputs[key] = rel(ts.combinePaths(dirname(file), options[key]));
  }
  return {
    path: rel(file),
    fileNames: (parsed.fileNames || []).map(rel),
    // A reference keeps the shape it was written with: a directory names the
    // project's directory, an explicit .json names the config file itself.
    projectReferences: (parsed.projectReferences || []).map((r) =>
      rel(ts.combinePaths(dirname(file), r.path.endsWith(".json") ? r.path : r.path.replace(/\/tsconfig\.json$/, "")))),
    // The include globs, resolved at the directory of the config declaring
    // them (extends included): a key outside the project's directory says
    // its documents may leave it, whether or not a file matched yet.
    wildcardDirectories: Object.keys(parsed.wildcardDirectories || {}).map(rel),
    declaresFiles: !declaresNoFiles,
    parsed: true,
    outputs,
    errors: diagnostics.length || errors.length ? [...errors, ...diagnostics] : [],
  };
}

function main(argv) {
  let typescriptDir = null;
  const rest = [];
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === "--typescript") {
      typescriptDir = argv[++i];
    } else {
      rest.push(argv[i]);
    }
  }
  const [checkout, ...configs] = rest;
  const out = { typescript: null, fallback: null, configs: [] };
  if (!checkout) {
    out.fallback = "no checkout argument";
    process.stdout.write(JSON.stringify(out));
    return 2;
  }
  const root = resolve(checkout);
  const { ts, error } = loadTypeScript(root, typescriptDir);
  if (!ts) {
    out.fallback = error;
    process.stdout.write(JSON.stringify(out));
    return 2;
  }
  out.typescript = ts.version;
  for (const config of configs) {
    try {
      out.configs.push(readConfig(ts, root, resolve(root, config)));
    } catch (failure) {
      out.configs.push({
        path: config,
        fileNames: [],
        projectReferences: [],
        declaresFiles: true,
        outputs: {},
        errors: [String(failure && failure.message ? failure.message : failure)],
      });
    }
  }
  process.stdout.write(JSON.stringify(out));
  return 0;
}

process.exitCode = main(process.argv.slice(2));
