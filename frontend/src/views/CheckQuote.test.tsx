// "Check a quote" in the Library's document preview: a closed disclosure, a quote held to
// the lengths the server takes, and the three verdicts in words, with the line of the
// document's text a found quote starts on and why an unchecked one was not compared.
import { act, cleanup, fireEvent, render, screen, waitFor } from "../test/rtl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { CheckQuote, lineOf } from "./CheckQuote";

const api = vi.hoisted(() => ({ checkQuote: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), ...api }));

const PLACE = { org: "acme", namespace: "team" };
const QUOTE = "Invoices go out on Fridays.";
const TEXT = "Billing\n\nReinvoices go out on Fridays.\nInvoices go out\non Fridays. Refunds are \uFB01nal.";
const FOUND = { verdict: "found", reason: "" };

function open(text = TEXT) {
  const view = render(<CheckQuote place={PLACE} sourceUri="notes/billing.md" revision={3} text={text} />);
  fireEvent.click(screen.getByRole("button", { name: "Check a quote" }));
  return view;
}

async function check(quote: string) {
  fireEvent.change(screen.getByLabelText("Quote"), { target: { value: quote } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Check quote" }));
  });
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Check a quote", () => {
  it("is closed until asked for", () => {
    render(<CheckQuote place={PLACE} sourceUri="notes/billing.md" revision={3} text={TEXT} />);
    const toggle = screen.getByRole("button", { name: "Check a quote" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByLabelText("Quote")).not.toBeInTheDocument();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByLabelText("Quote")).toHaveAccessibleDescription(/At least 12 characters/);
  });

  it("sends the quote for the document and its revision, and says where it was found", async () => {
    api.checkQuote.mockResolvedValue(FOUND);
    const { container } = open();
    await check(QUOTE);
    expect(api.checkQuote).toHaveBeenCalledWith(PLACE, "notes/billing.md", 3, QUOTE, expect.any(AbortSignal));
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Found");
    // Line 3 holds the words inside "Reinvoices": the whole words start on line 4.
    expect(status).toHaveTextContent(
      "These words are in this document's text, starting on line 4 of 5 of the extracted text.",
    );
    expect(status).toHaveTextContent("it does not say whether they support a claim");
    expect(await axeViolations(container)).toEqual([]);
  });

  it("names no line for a found quote this page cannot place", async () => {
    api.checkQuote.mockResolvedValue(FOUND);
    open();
    // The server folds compatibility forms such as a ligature; this page's search does not.
    await check("Refunds are final.");
    expect(screen.getByRole("status")).toHaveTextContent("These words are in this document's text. The check");
  });

  it("finds the line of a quote on whole words, whatever the spacing between them", () => {
    expect(lineOf(TEXT, "Invoices   go out on\tFridays.")).toBe(4);
    expect(lineOf(TEXT, "Billing")).toBe(1);
    // A quote whose edge is punctuation has no word to end there.
    expect(lineOf("a (b) c\n(see note) here", "(see note)")).toBe(2);
    expect(lineOf("price is $5.00 (net)", "is $5.00 (net)")).toBe(1);
    // Cut inside a word at either edge, or in another case: no line.
    expect(lineOf(TEXT, "voices go out on Fridays.")).toBe(0);
    expect(lineOf(TEXT, "Invoices go out on Friday")).toBe(0);
    expect(lineOf(TEXT, "invoices go out on fridays.")).toBe(0);
    expect(lineOf(TEXT, "   ")).toBe(0);
  });

  it("says a quote that is not in the text is not found, and why a match can fail", async () => {
    api.checkQuote.mockResolvedValue({ verdict: "not_in_cited_revision", reason: "" });
    const { container } = open();
    await check("Invoices go out on Mondays.");
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Not found");
    expect(status).toHaveTextContent("exact and on whole words");
    expect(await axeViolations(container)).toEqual([]);
  });

  it.each([
    ["superseded", "The document changed after it was opened here."],
    ["missing", "The document is no longer in this library."],
    ["unreadable", "You can no longer read this document."],
    ["revision_not_recorded", "This document has no revision number yet"],
    ["quote_too_short", "The quote is shorter than 12 characters"],
    ["too_large", "This document's text is longer than a check reads."],
    ["over_budget", "This document is past what one check reads."],
    ["a_later_reason", "Nothing was compared (a_later_reason)."],
  ])("says why nothing was compared: %s", async (reason, words) => {
    api.checkQuote.mockResolvedValue({ verdict: "unchecked", reason });
    open();
    await check(QUOTE);
    const status = screen.getByRole("status");
    expect(status).toHaveTextContent("Not checked");
    expect(status).toHaveTextContent(words);
  });

  it("refuses a quote outside the lengths the check takes, without a call", async () => {
    const { container } = open();
    // Twelve characters once the spacing is evened out, not as typed.
    await check("  too    short ");
    const field = screen.getByLabelText("Quote");
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(/Enter at least 12 characters\..*At least 12 characters/);
    expect(await axeViolations(container)).toEqual([]);
    await check("x".repeat(2001));
    expect(field).toHaveAccessibleDescription(/Enter at most 2,000 characters\./);
    expect(api.checkQuote).not.toHaveBeenCalled();
    // The error leaves with the next keystroke.
    fireEvent.change(field, { target: { value: QUOTE } });
    expect(field).not.toHaveAttribute("aria-invalid");
  });

  it("drops a verdict when the quote changes", async () => {
    api.checkQuote.mockResolvedValue(FOUND);
    open();
    await check(QUOTE);
    expect(screen.getByRole("status")).toHaveTextContent("Found");
    fireEvent.change(screen.getByLabelText("Quote"), { target: { value: `${QUOTE} And more.` } });
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("words a failed check with its request id and keeps the form", async () => {
    api.checkQuote.mockRejectedValue(
      new ApiError({
        status: 503,
        code: "BACKEND_UNAVAILABLE",
        message: "the store did not answer",
        requestId: "req-7",
      }),
    );
    const { container } = open();
    await check(QUOTE);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(/^Couldn't check the quote: /);
    expect(alert).toHaveTextContent("req-7");
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    expect(screen.getByLabelText("Quote")).toHaveValue(QUOTE);
    expect(await axeViolations(container)).toEqual([]);
  });

  it("stays focusable while a check runs, and takes no second press", async () => {
    let answer: (a: unknown) => void = () => {};
    api.checkQuote.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    open();
    await check(QUOTE);
    const button = screen.getByRole("button", { name: "Check quote" });
    expect(button).toHaveAttribute("aria-busy", "true");
    fireEvent.click(button);
    expect(api.checkQuote).toHaveBeenCalledTimes(1);
    await act(async () => answer(FOUND));
    await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
    expect(screen.getByRole("status")).toHaveTextContent("These words are in this document's text");
  });

  it("aborts the check in flight when the preview closes", async () => {
    let signal: AbortSignal | undefined;
    api.checkQuote.mockImplementation((_p, _u, _r, _q, s: AbortSignal) => {
      signal = s;
      return new Promise(() => {});
    });
    const { unmount } = open();
    await check(QUOTE);
    expect(signal?.aborted).toBe(false);
    unmount();
    expect(signal?.aborted).toBe(true);
  });
});
