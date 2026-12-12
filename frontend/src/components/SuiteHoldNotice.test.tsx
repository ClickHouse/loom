import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { type SuiteHold, SuiteHoldNotice, suiteHold } from "./SuiteHoldNotice";

// What a write refused by a required regression suite shows in place: the key, the suite,
// its state, the hash results are recorded under and who acts next.

const SHA = "9f".repeat(32);
const MESSAGE = `'glossary/arr' is held by required regression suite 'finance-terms' (revision 4, failed).`;

const entry = {
  memory_key: "glossary/arr",
  suite: "finance-terms",
  revision: 4,
  state: "failed",
  passed: 5,
  failed: 2,
  unavailable: 0,
  content_sha256: SHA,
};

const refusal = (detail: Record<string, unknown>, code = "CHECKS_REQUIRED") =>
  new ApiError({ status: 409, code, message: MESSAGE, detail });

const HOLD: SuiteHold = {
  memoryKey: "glossary/arr",
  sourceUri: "",
  suite: "finance-terms",
  revision: 4,
  state: "failed",
  counts: { passed: 5, failed: 2, unavailable: 0 },
  contentSha256: SHA,
  total: 1,
  message: MESSAGE,
};

afterEach(cleanup);

describe("suiteHold", () => {
  it("reads the first held entry and the total from the refusal", () => {
    const second = { ...entry, memory_key: "glossary/mrr" };
    expect(suiteHold(refusal({ held: [entry, second], held_total: 7 }))).toEqual({ ...HOLD, total: 7 });
    // A refusal that counts nothing holds the one key it lists.
    expect(suiteHold(refusal({ held: [entry] }))).toEqual(HOLD);
    // A narrowed token is served no state and no counts.
    const { passed: _p, failed: _f, unavailable: _u, ...narrowed } = { ...entry, state: "" };
    expect(suiteHold(refusal({ held: [narrowed], held_total: 1 }))).toEqual({ ...HOLD, state: "", counts: null });
  });

  it("answers null for another error and for a refusal with no held list", () => {
    expect(suiteHold(new Error("network down"))).toBeNull();
    expect(suiteHold(refusal({ held: [entry] }, "LOCKED"))).toBeNull();
    for (const held of [undefined, [], "glossary/arr", ["glossary/arr"], [null], [{ suite: "finance-terms" }]])
      expect(suiteHold(refusal({ held, held_total: 1 }))).toBeNull();
  });
});

describe("SuiteHoldNotice", () => {
  it("a writer sees no link to the suite", async () => {
    const { container } = render(<SuiteHoldNotice hold={HOLD} admin={false} retry="save" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("Held by a required regression suite");
    expect(notice).toHaveTextContent("glossary/arr");
    expect(notice).toHaveTextContent("Suite finance-terms, revision 4");
    expect(notice).toHaveTextContent("2 failed");
    expect(notice).toHaveTextContent(`Content hash${SHA}`);
    expect(screen.getByRole("button", { name: "Copy hash" })).toBeInTheDocument();
    expect(notice).toHaveTextContent(
      "An administrator of the namespace records passing results for this hash. Then save again.",
    );
    expect(notice).not.toHaveTextContent("more key");
    expect(screen.queryByRole("link")).toBeNull();
    expect(await axeViolations(container)).toEqual([]);
  });

  it("an administrator's link opens the suite's page", async () => {
    useStore.setState({ view: "memories" });
    const { container } = render(<SuiteHoldNotice hold={HOLD} admin retry="restore" />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Record passing results for this hash from a runner, then restore again.",
    );
    expect(await axeViolations(container)).toEqual([]);
    expect(screen.getByRole("link", { name: /How a runner records results/ }).getAttribute("href")).toContain(
      "record-results-from-a-runner",
    );
    const link = screen.getByRole("link", { name: "Open suite finance-terms" });
    expect(link.getAttribute("href")).toContain("suite=finance-terms");
    await userEvent.click(link);
    expect(useStore.getState().view).toBe("admin:suites");
    expect(new URLSearchParams(window.location.search).get("suite")).toBe("finance-terms");
  });

  it("a narrowed token's notice shows no state", () => {
    render(<SuiteHoldNotice hold={{ ...HOLD, state: "", counts: null }} admin={false} retry="save" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("glossary/arr");
    expect(notice).toHaveTextContent("Suite finance-terms, revision 4");
    expect(notice).toHaveTextContent(SHA);
    for (const words of ["failed", "No results yet", "could not run", "Results outdated"])
      expect(notice).not.toHaveTextContent(words);
  });

  it("with no hash served the notice shows the server's sentence and no copy control", () => {
    render(<SuiteHoldNotice hold={{ ...HOLD, contentSha256: "" }} admin={false} retry="save" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent(MESSAGE);
    expect(notice).not.toHaveTextContent("Content hash");
    expect(screen.queryByRole("button", { name: "Copy hash" })).toBeNull();
  });

  it("names how many more keys are held", () => {
    const view = render(<SuiteHoldNotice hold={{ ...HOLD, total: 3 }} admin={false} retry="save" />);
    expect(screen.getByRole("alert")).toHaveTextContent("2 more keys are held");
    view.rerender(<SuiteHoldNotice hold={{ ...HOLD, total: 2 }} admin={false} retry="save" />);
    expect(screen.getByRole("alert")).toHaveTextContent("1 more key is held");
  });

  it("a document's refusal shows the address and says results are recorded under it", async () => {
    const { memory_key: _key, ...rest } = entry;
    const document = { source_uri: "docs/policies/refunds.md", ...rest };
    const hold = suiteHold(refusal({ held: [document, { ...document, source_uri: "docs/tax.md" }], held_total: 3 }));
    expect(hold).toEqual({ ...HOLD, memoryKey: "", sourceUri: "docs/policies/refunds.md", total: 3 });
    const { container, rerender } = render(<SuiteHoldNotice hold={hold!} admin retry="add" />);
    const notice = screen.getByRole("alert");
    expect(notice).toHaveTextContent("docs/policies/refunds.md");
    expect(notice).toHaveTextContent("Suite finance-terms, revision 4");
    expect(notice).toHaveTextContent("2 failed");
    expect(notice).toHaveTextContent(`Content hash${SHA}`);
    expect(screen.getByRole("button", { name: "Copy hash" })).toBeInTheDocument();
    expect(notice).toHaveTextContent("2 more documents are held");
    expect(notice).not.toHaveTextContent("more key");
    expect(notice).toHaveTextContent(
      "Record passing results for this hash from a runner, under the document's address, then add again.",
    );
    expect(screen.getByRole("link", { name: "Open suite finance-terms" })).toBeInTheDocument();
    expect(await axeViolations(container)).toEqual([]);
    // Another role reads who records them, and gets no link.
    rerender(<SuiteHoldNotice hold={{ ...hold!, total: 2 }} admin={false} retry="add" />);
    expect(screen.getByRole("alert")).toHaveTextContent("1 more document is held");
    expect(screen.getByRole("alert")).toHaveTextContent(
      "An administrator of the namespace records passing results for this hash. Then add again.",
    );
    expect(screen.queryByRole("link")).toBeNull();
  });
});
