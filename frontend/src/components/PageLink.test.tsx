import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useStore } from "../lib/state";
import { PageLink, referencePage } from "./PageLink";

const REPORT = "0123456789abcdef0123456789abcdef";

beforeEach(() => {
  window.history.replaceState(null, "", "/admin/review_queue?namespace=team&tab=reports");
});
afterEach(cleanup);

describe("a link to a page of the dashboard", () => {
  // Fails when a run or a report reference names another page or loses part of its id, or
  // when a reference no page opens, or one with no id, becomes a link.
  it("maps a run and a report reference to their pages and nothing else", () => {
    expect(referencePage("run:r-7.a")).toEqual({ view: "runs", query: { run: "r-7.a" } });
    // The id is everything after the first colon.
    expect(referencePage("run:a:b")).toEqual({ view: "runs", query: { run: "a:b" } });
    expect(referencePage(`report:${REPORT}`)).toEqual({
      view: "admin:review_queue",
      query: { tab: "reports", report: REPORT },
    });
    for (const ref of ["gap:g-1", "reflection:r-1", "memory:m", "run:", "report:", "run", ""])
      expect(referencePage(ref)).toBeNull();
  });

  // Fails when the label is not the link's accessible name, when the link's address is not
  // the page with exactly its query and namespace, or when a plain click does not move there.
  it("names the link by its label and keeps the address of the page", async () => {
    render(
      <>
        <PageLink
          view="admin:review_queue"
          query={{ tab: "corrections", correction: "cor-1" }}
          namespace="team"
          label="Open correction cor-1"
        >
          cor-1
        </PageLink>
        <PageLink mono={false} view="runs" query={{ run: "r-7" }} namespace="other">
          List all
        </PageLink>
      </>,
    );
    const named = screen.getByRole("link", { name: "Open correction cor-1" });
    expect(named).toHaveTextContent("cor-1");
    const to = new URL(named.getAttribute("href") ?? "", window.location.origin);
    expect(to.pathname).toBe("/admin/review_queue");
    expect(Object.fromEntries(to.searchParams)).toEqual({ tab: "corrections", correction: "cor-1", namespace: "team" });
    // Without a label the text names the link.
    const plain = screen.getByRole("link", { name: "List all" });
    expect(new URL(plain.getAttribute("href") ?? "", window.location.origin).searchParams.get("namespace")).toBe(
      "other",
    );
    await userEvent.click(named);
    expect(useStore.getState().view).toBe("admin:review_queue");
    expect(new URLSearchParams(window.location.search).get("correction")).toBe("cor-1");
    expect(new URLSearchParams(window.location.search).get("tab")).toBe("corrections");
  });
});
