// An error toast reads "<context>: <the server's words>" — one lead-in, never two — keeps a
// code's own sentence, and stays up long enough to read, or with an action until it runs.
import { act, cleanup, render, screen, within } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../lib/errors";
import { axeViolations } from "../test/axe";
import { ToastViewport, errorToastMs, toast, toastError, toastErrorLine } from "./Toast";
import { committedAnyway } from "../lib/errorWords";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("toastError", () => {
  it("uses the context as the only lead-in and keeps the retry advice", async () => {
    render(<ToastViewport />);
    act(() =>
      toastError(
        "Couldn't delete Research notes",
        new ApiError({
          status: 429,
          code: "RATE_LIMITED",
          message: "namespace 'x' exceeded its rate limit",
          requestId: "req-9",
          detail: { category: "capacity", retryable: true, retry_after_s: 4 },
        }),
      ),
    );
    expect(
      await screen.findByText(
        "Couldn't delete Research notes: Over a limit for now — namespace 'x' exceeded its rate limit. Try again in 4 s.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("request id req-9")).toBeInTheDocument();
    act(() =>
      toastError(
        "Couldn't save",
        new ApiError({ status: 409, code: "PRECONDITION_FAILED", message: "the upload expired" }),
      ),
    );
    expect(await screen.findByText("Couldn't save: the upload expired.")).toBeInTheDocument();
  });

  it("keeps the may-have-committed warning on a write that lost its connection", async () => {
    render(<ToastViewport />);
    act(() => toastError("Save failed", new TypeError("Failed to fetch")));
    expect(
      await screen.findByText(
        "Save failed: Lost connection to Loom mid-request. The work may still have committed on the server — re-check the list before retrying.",
      ),
    ).toBeInTheDocument();
  });

  it("says a committed write went through, not that it failed, for a delete too", async () => {
    render(<ToastViewport />);
    act(() =>
      toastError(
        "Delete failed",
        new ApiError({
          status: 503,
          code: "PUBLICATION_PENDING",
          message: "the write is committed; do not repeat it",
          detail: { category: "dependency", retryable: false, committed: true },
        }),
      ),
    );
    expect(
      await screen.findByText(
        "Done, but lists and search have not caught up yet, so this page may still show the old state. Don't send it once more; reload in a moment to see the result.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Delete failed/)).toBeNull();
    // Information, not a failure: no alert, no danger icon.
    expect(document.querySelector("[data-toast-kind]")).toHaveAttribute("data-toast-kind", "info");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("gives a caller's own line the request id, and one toast per key", async () => {
    render(<ToastViewport />);
    const err = (id: string) => new ApiError({ status: 503, message: "down", requestId: id });
    act(() => toastErrorLine("Expand of beta failed: down.", err("req-1"), { key: "expand" }));
    expect(await screen.findByText("request id req-1")).toBeInTheDocument();
    act(() => toastErrorLine("Expand of gamma failed: down.", err("req-2"), { key: "expand" }));
    expect(await screen.findByText("Expand of gamma failed: down.")).toBeInTheDocument();
    expect(screen.queryByText("Expand of beta failed: down.")).toBeNull();
  });

  // Fails if a caller's own line drops its Retry, or the toast leaves on the error's clock
  // before a keyboard or screen-reader user reaches the button (WCAG 2.2.1).
  it("gives a caller's own line its action, which stays until it runs", async () => {
    vi.useFakeTimers();
    const { container } = render(<ToastViewport />);
    const retry = vi.fn();
    const line = "Could not check where blocks reaches. Nothing was saved. Lost connection to Loom.";
    act(() => toastErrorLine(line, new TypeError("Failed to fetch"), { action: { label: "Retry", run: retry } }));
    act(() => vi.advanceTimersByTime(20_000));
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent(line);
    vi.useRealTimers();
    expect(await axeViolations(container)).toEqual([]);
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // Fails if toastError drops a caller's action or `onLeave`, if an action raised with
  // `focus` (an Undo's Retry, the one control that can send it again) leaves the focus where
  // it was, or if one raised without it takes the focus.
  it("gives the focus to an action raised with it, and runs the caller's onLeave", async () => {
    render(
      <>
        <button type="button">Actions for blocks</button>
        <ToastViewport />
      </>,
    );
    const row = screen.getByRole("button", { name: "Actions for blocks" });
    row.focus();
    act(() => void toast("Retired blocks.", "ok", { action: { label: "Undo", run: () => {} } }));
    expect(row).toHaveFocus();
    const rollout = new ApiError({ status: 503, code: "OVERLOADED", detail: { reason: "rollout_incomplete" } });
    const onLeave = vi.fn(() => row.focus());
    const action = { label: "Retry", run: () => {}, focus: true };
    act(() => toastError("Couldn't change blocks", rollout, { action, onLeave }));
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(retry).toHaveFocus();
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Couldn't change blocks: Loom is finishing an upgrade on its servers");
    await userEvent.click(within(alert).getByRole("button", { name: "Dismiss notification" }));
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(row).toHaveFocus();
  });

  it("words a failed read as a read: no may-have-committed warning", async () => {
    render(<ToastViewport />);
    act(() => toastError("Load failed", new DOMException("signal timed out", "TimeoutError"), { read: true }));
    expect(await screen.findByText("Load failed: Loom didn't answer in time.")).toBeInTheDocument();
  });

  it("keeps an identifier at the start of the server's words as it is", async () => {
    render(<ToastViewport />);
    act(() =>
      toastError(
        "Save failed",
        new ApiError({ status: 403, code: "AUTH_INSUFFICIENT", message: "memory.set needs writer on t" }),
      ),
    );
    expect(
      await screen.findByText("Save failed: Your role doesn't allow this — memory.set needs writer on t."),
    ).toBeInTheDocument();
  });

  it("adds only the code when a coded refusal carries no message", async () => {
    render(<ToastViewport />);
    act(() => toastError("Pin failed", new ApiError({ status: 422, code: "BAD_SHA" })));
    expect(await screen.findByText("Pin failed: error code BAD_SHA.")).toBeInTheDocument();
  });

  it("stays up longer for a longer line, at most 20 s", async () => {
    vi.useFakeTimers();
    render(<ToastViewport />);
    const long = "x".repeat(150);
    toastError("Couldn't save", new Error(long));
    await act(() => vi.dynamicImportSettled());
    act(() => vi.advanceTimersByTime(8_000));
    expect(screen.getByText(`Couldn't save: ${long}`)).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(errorToastMs(`Couldn't save: ${long}`)));
    expect(screen.queryByText(`Couldn't save: ${long}`)).toBeNull();
    expect(errorToastMs("y".repeat(10_000))).toBe(20_000);
  });
});

describe("an internal error's toast", () => {
  it("says the request id once: in the line, with no second line under it", async () => {
    render(<ToastViewport />);
    act(() =>
      toastError(
        "Save failed",
        new ApiError({
          status: 500,
          code: "INTERNAL_ERROR",
          message: "internal error; request_id=r9",
          requestId: "r9",
          detail: { category: "internal", retryable: false },
        }),
      ),
    );
    expect(
      await screen.findByText(
        "Save failed: Loom hit an internal error. If it keeps happening, tell your operator. Request id r9. It may have been saved; check before trying again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("request id r9")).toBeNull();
  });
});

describe("committedAnyway", () => {
  it("tells a write's catch that a committed write went through, and toasts every failure", async () => {
    render(<ToastViewport />);
    const pending = new ApiError({ status: 503, code: "PUBLICATION_PENDING", requestId: "req-p", detail: {} });
    let committed = false;
    act(() => {
      committed = committedAnyway("Save failed", pending);
    });
    expect(committed).toBe(true);
    expect(await screen.findByText(/^Done, but lists and search have not caught up yet/)).toBeInTheDocument();
    expect(screen.getByText("request id req-p")).toBeInTheDocument();
    act(() => {
      committed = committedAnyway("Save failed", new ApiError({ status: 409, message: "the row changed" }));
    });
    expect(committed).toBe(false);
    expect(await screen.findByText(/^Save failed: /)).toBeInTheDocument();
  });
});
