import { cleanup, render, screen } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { acceptInvite } from "../api/invites";
import { INVITE_LINK, takeInviteLink } from "../lib/inviteLink";
import { ApiError } from "../lib/errors";
import { useStore } from "../lib/state";
import { InvitationCard } from "./InvitationCard";

// An invitation link's secret rides in the fragment; boot moves it into the tab's session so
// a sign-in keeps it, and the card accepts it as the signed-in person.

vi.mock("../api/invites", () => ({ acceptInvite: vi.fn() }));

beforeEach(() => {
  sessionStorage.clear();
  vi.mocked(acceptInvite).mockReset();
  useStore.setState({ identity: { org: "dev", namespace: "home", agent: "loom-ui" } });
});
afterEach(() => cleanup());

describe("takeInviteLink", () => {
  it("moves the link out of the address into the session", () => {
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=team%2Falerts");
    takeInviteLink();
    expect(window.location.pathname + window.location.hash).toBe("/spaces");
    expect(JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null")).toEqual({
      secret: "s3cret",
      org: "dev",
      namespace: "team/alerts",
    });
  });

  it("leaves any other fragment alone", () => {
    history.replaceState(null, "", "/spaces#token=x");
    takeInviteLink();
    expect(window.location.hash).toBe("#token=x");
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
  });
});

function opened(): void {
  sessionStorage.setItem(INVITE_LINK, JSON.stringify({ secret: "s3cret", org: "dev", namespace: "alerts" }));
  render(<InvitationCard />);
}

describe("InvitationCard", () => {
  it("accepts as the signed-in person and switches to the namespace", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "alerts", role: "writer" });
    const user = userEvent.setup();
    opened();
    expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to alerts.");
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(acceptInvite).toHaveBeenCalledWith(expect.objectContaining({ org: "dev", namespace: "alerts" }), "s3cret");
    expect(useStore.getState().identity?.namespace).toBe("alerts");
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
  });

  it("opens an accepted collection in the Library, keeping the namespace in use", async () => {
    vi.mocked(acceptInvite).mockResolvedValue({ namespace: "col-runbooks", role: "viewer" });
    const real = useStore.getState().navigate;
    const navigate = vi.fn();
    useStore.setState({ navigate });
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(navigate).toHaveBeenCalledWith("knowledge", { query: { collection: "col-runbooks" } });
    expect(useStore.getState().identity?.namespace).toBe("home");
    useStore.setState({ navigate: real });
  });

  it("says why a spent link is refused and offers only Close", async () => {
    vi.mocked(acceptInvite).mockRejectedValue(
      new ApiError({
        status: 404,
        code: "NOT_FOUND",
        message: "this invitation link is used, cancelled or expired: ask for a new one",
      }),
    );
    const user = userEvent.setup();
    opened();
    await user.click(screen.getByRole("button", { name: "Accept invitation" }));
    expect(await screen.findByText(/used, cancelled or expired/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept invitation" })).toBeNull();
    expect(sessionStorage.getItem(INVITE_LINK)).toBeNull();
    expect(useStore.getState().identity?.namespace).toBe("home");
  });

  it("shows nothing without an invitation", () => {
    render(<InvitationCard />);
    expect(screen.queryByRole("region", { name: "Invitation" })).toBeNull();
  });
});

describe("InvitationCard on an address that still carries the link", () => {
  it("takes the link from the address itself", () => {
    history.replaceState(null, "", "/spaces#invite=s3cret&org=dev&namespace=alerts");
    render(<InvitationCard />);
    expect(screen.getByRole("region", { name: "Invitation" })).toHaveTextContent("You're invited to alerts.");
    expect(window.location.hash).toBe("");
  });
});
