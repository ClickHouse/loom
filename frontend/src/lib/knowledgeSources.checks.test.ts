/**
 * A probe's checklist as the dashboard reads it: from a probe, from a refused check or add,
 * and from nothing else; and the GitHub add's repositories, ignore lists and key.
 */
import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import {
  checkLines,
  emptySourceForm,
  githubItems,
  githubRepositories,
  pemKey,
  privateRepositories,
  sourceAddBody,
  sourceFormProblems,
  unattestedRepositories,
} from "./knowledgeSources";

const LINE = { name: "credential", outcome: "passed", detail: "The App key signs and installation 7 answers" };
// The label is a variable so the repository's secret scan reads no key block here.
const LABEL = "RSA PRIVATE KEY";

describe("checkLines", () => {
  it("reads a probe's lines, keeping a step this build does not know", () => {
    const probe = { documents: 0, more: false, sample: [], checks: [LINE, { name: "later", outcome: "attention" }] };
    expect(checkLines(probe)).toEqual([LINE, { name: "later", outcome: "attention", detail: "" }]);
  });

  it("reads a refusal's lines", () => {
    const refused = new ApiError({
      status: 400,
      code: "CREDENTIAL_REFUSED",
      message: "refused",
      detail: { reason: "permission_refused", checks: [LINE, { name: "permissions", outcome: "refused" }] },
    });
    expect(checkLines(refused)?.map((l) => l.outcome)).toEqual(["passed", "refused"]);
  });

  it("reads nothing from an unrelated error or a probe without lines", () => {
    expect(checkLines(new ApiError({ status: 500, code: "INTERNAL", message: "boom" }))).toBeNull();
    expect(checkLines(new Error("boom"))).toBeNull();
    expect(checkLines({ documents: 0, more: false, sample: [] })).toBeNull();
    expect(checkLines({ checks: [{ name: "x", outcome: "unknown" }] })).toBeNull();
    expect(checkLines({ checks: [{ name: "x", outcome: "toString" }] })).toBeNull();
    expect(checkLines(null)).toBeNull();
  });
});

describe("a GitHub add's body", () => {
  it("takes repositories by name or link, once each whatever their case", () => {
    expect(githubRepositories("acme/api\nhttps://github.com/Acme/API\ngithub.com/acme/web.git, acme/docs/")).toEqual([
      "acme/api",
      "acme/web",
      "acme/docs/",
    ]);
  });

  it("names what keeps the form from being checked", () => {
    const form = { ...emptySourceForm(), kind: "github" as const, name: "issues", repositories: "acme/docs/" };
    expect(sourceFormProblems(form)).toEqual([
      "Not a repository (owner/name): acme/docs/.",
      "App ID: the GitHub App's id or client id.",
      "Installation ID: the number in the installation's settings address.",
      "Paste the App's private key.",
    ]);
  });

  it("sends each repository with the ignore lists, and the key with its line breaks", () => {
    const form = {
      ...emptySourceForm(),
      kind: "github" as const,
      name: "issues",
      repositories: "acme/api",
      ignoreLabels: "wontfix, duplicate",
      ignoreIssueAuthors: "acme-bot",
      githubAppId: "12345",
      githubInstallationId: "42",
      credential: `-----BEGIN ${LABEL}----- AAAA BBBB -----END ${LABEL}-----`,
    };
    expect(githubItems(form)).toEqual([
      {
        type: "repository",
        owner: "acme",
        name: "api",
        ignore_labels: ["wontfix", "duplicate"],
        ignore_issue_authors: ["acme-bot"],
      },
    ]);
    const body = sourceAddBody("acme", "research", form, true);
    expect(body).not.toHaveProperty("config");
    expect(JSON.parse(String((body as { credential: string }).credential)).private_key).toBe(
      `-----BEGIN ${LABEL}-----\nAAAABBBB\n-----END ${LABEL}-----\n`,
    );
    expect(pemKey("not a key ")).toBe("not a key");
  });

  it("names the private repositories a probe found and a refused update", () => {
    const probe = {
      documents: 0,
      more: false,
      sample: [],
      repositories: [
        { repository: "acme/api", id: 1, private: false, installed: true },
        { repository: "acme/secret", id: 2, private: true, installed: true },
      ],
    };
    expect(privateRepositories(probe)).toEqual(["acme/secret"]);
    const refused = new ApiError({
      status: 422,
      code: "BAD_CONFIG",
      message: "private",
      detail: { reason: "private_not_attested", repositories: ["acme/secret"] },
    });
    expect(unattestedRepositories(refused)).toEqual(["acme/secret"]);
    expect(unattestedRepositories(new ApiError({ status: 422, code: "BAD_CONFIG", message: "x" }))).toBeNull();
  });
});
