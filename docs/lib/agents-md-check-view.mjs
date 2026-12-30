// Paints a check result. Text goes in with textContent so a repository file cannot
// inject markup. The scan itself is instructions-lint.mjs.

import { LINE_GUIDANCE, MAX_INSTRUCTION_FILES, summaryLine } from "./instructions-lint.mjs";

const LESSON_HREF = "/docs/use-cases/memory-linked-to-code?ref=agents-md-check";
const GUIDANCE_HREF = "https://code.claude.com/docs/en/memory";

function el(name, className, text) {
  const node = document.createElement(name);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function fileSummary(file) {
  if (file.skipped) return `${file.path}, not read (${file.skipped})`;
  const parts = [file.path, `${file.lines} ${file.lines === 1 ? "line" : "lines"}`];
  if (file.missing.length > 0) {
    parts.push(`${file.missing.length} ${file.missing.length === 1 ? "missing path" : "missing paths"}`);
  }
  if (file.overGuidance) parts.push("over 200 lines");
  return parts.join(", ");
}

function fileBody(file, pathsUnchecked) {
  const body = el("div", "file-body");
  if (file.skipped) {
    body.append(el("p", null, `Not read: ${file.skipped}.`));
    return body;
  }
  const length = el("p");
  length.append(`${file.lines} ${file.lines === 1 ? "line" : "lines"}.`);
  if (file.overGuidance) {
    length.append(" Claude Code's docs say to target under 200 lines per CLAUDE.md. ");
    const link = el("a", null, "Claude Code memory docs");
    link.href = GUIDANCE_HREF;
    length.append(link);
  } else if (file.lines > LINE_GUIDANCE) {
    length.append(" The 200 line guidance is for CLAUDE.md.");
  }
  body.append(length);
  if (pathsUnchecked) return body;
  if (file.missing.length === 0) {
    body.append(el("p", null, "No path in this file is missing."));
  } else {
    const list = el("ul");
    for (const finding of file.missing) {
      const item = el("li");
      const where = finding.inCodeBlock ? " (in a code block)" : "";
      item.append(el("span", null, `Line ${finding.line}, ${finding.value} no longer exists${where}.`));
      if (finding.lineText?.trim()) item.append(el("span", "line", finding.lineText.trim()));
      if (finding.suggestions?.length) {
        item.append(el("span", "line", `Same name at ${finding.suggestions.join(", ")}`));
      }
      list.append(item);
    }
    body.append(list);
  }
  if (file.symbols > 0) {
    const noun = file.symbols === 1 ? "symbol" : "symbols";
    body.append(
      el(
        "p",
        null,
        `${file.symbols} ${noun} in backticks. These need a code index to check. ClickHouse Loom checks them against the indexed head.`,
      ),
    );
  }
  return body;
}

function duplicateBody(report) {
  const details = el("details");
  details.open = true;
  const summary = el("summary");
  summary.textContent = `${report.duplicates.length} duplicated ${report.duplicates.length === 1 ? "line" : "lines"}`;
  details.append(summary);
  const list = el("ul");
  for (const row of report.duplicates) {
    const item = el("li");
    item.append(el("span", null, row.text));
    const where = report.paste ? `Repeated ${row.count} times in ${row.files[0]}.` : `In ${row.files.join(", ")}.`;
    item.append(el("span", "line", where));
    list.append(item);
  }
  details.append(list);
  return details;
}

export function fillReport(container, report) {
  container.replaceChildren();
  const summary = el("p", "summary", summaryLine(report.summary, report.pathsUnchecked));
  container.append(summary);
  if (report.pathsUnchecked) {
    container.append(
      el(
        "p",
        null,
        "Path checks need the repository tree. Pasting one file checks its length and lines repeated inside it.",
      ),
    );
  }
  if (report.omitted.length > 0) {
    container.append(
      el(
        "p",
        null,
        `${report.omitted.length} more instruction files were not read. This check reads ${MAX_INSTRUCTION_FILES} files.`,
      ),
    );
  }
  if (report.files.length === 0) {
    container.append(el("p", null, "No CLAUDE.md, AGENTS.md, or similar instruction file was found."));
  }
  for (const file of report.files) {
    const details = el("details");
    details.open = file.missing.length > 0 || file.overGuidance || file.symbols > 0 || Boolean(file.skipped);
    const summaryNode = el("summary");
    summaryNode.textContent = fileSummary(file);
    details.append(summaryNode, fileBody(file, report.pathsUnchecked));
    container.append(details);
  }
  if (report.duplicates.length > 0) container.append(duplicateBody(report));
  else if (report.files.some((file) => !file.skipped)) {
    const none = report.paste
      ? "No line of 30 characters or more is repeated in this file."
      : "No line of 30 characters or more is repeated across these files.";
    container.append(el("p", null, none));
  }
  const closer = el("p", "loom-line");
  closer.append(
    "ClickHouse Loom keeps a lesson tied to the code it names and flags that lesson when the code changes. ",
  );
  const link = el("a", null, "Memory linked to code");
  link.href = LESSON_HREF;
  closer.append(link, ".");
  container.append(closer);
}
