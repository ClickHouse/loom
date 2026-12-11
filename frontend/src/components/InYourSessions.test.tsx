import { cleanup, render, screen } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import type { MyNamespaceEntry } from "../api";
import { InYourSessions } from "./InYourSessions";

// What a namespace's row says it gives the caller's agent sessions once it is taken up.

const row = (over: Partial<MyNamespaceEntry>) => ({ namespace: "team", ...over }) as MyNamespaceEntry;
const noTakeUp = () => Promise.resolve();

describe("InYourSessions", () => {
  afterEach(cleanup);

  it("says the plugins add its file rules", () => {
    render(<InYourSessions entry={row({ in_sessions: true })} onTakeUp={noTakeUp} />);
    expect(screen.getByText("In your sessions: its guide and pinned memories at session start.")).toBeTruthy();
    expect(
      screen.getByText("With the Loom coding plugins: its file rules when you edit a matching file."),
    ).toBeTruthy();
  });

  it("says nothing of file rules for a namespace that is not taken up", () => {
    render(<InYourSessions entry={row({ in_sessions: false })} onTakeUp={noTakeUp} />);
    expect(screen.getByText("Not in your sessions.")).toBeTruthy();
    expect(screen.queryByText(/file rules/)).toBeNull();
  });
});
