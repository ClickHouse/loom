import { cleanup, render, screen, waitFor } from "../test/rtl";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cancelInvite, isPersonSpelling, listInvites } from "../api/invites";
import { InviteSent, OpenInvitations } from "./Invitations";

vi.mock("../api/invites", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/invites")>();
  return { ...actual, listInvites: vi.fn(), cancelInvite: vi.fn(async () => ({ cancelled: true })) };
});
afterEach(() => cleanup());

const sent = {
  outcome: "invited" as const,
  role: "writer" as const,
  subject: "",
  invite_id: "abc",
  link_path: "/spaces#invite=s3cret&org=dev&namespace=team",
  url: "",
  expires_at: "2026-12-11T12:00:00Z",
  emailed: false,
};

describe("InviteSent", () => {
  it("hands over the link on this page's address when the server knows none", () => {
    render(<InviteSent email="pat@example.com" result={sent} />);
    expect(screen.getByRole("status")).toHaveTextContent("No account in this org has verified pat@example.com.");
    expect(
      screen.getByText(`${window.location.origin}/spaces#invite=s3cret&org=dev&namespace=team`),
    ).toBeInTheDocument();
  });

  it("says it was emailed, and still shows the server's link", () => {
    render(
      <InviteSent
        email="pat@example.com"
        result={{ ...sent, emailed: true, url: "https://loom.example.com/spaces#x" }}
      />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Emailed an invitation to pat@example.com.");
    expect(screen.getByText("https://loom.example.com/spaces#x")).toBeInTheDocument();
  });
});

describe("OpenInvitations", () => {
  it("lists the open invitations and cancels one", async () => {
    vi.mocked(listInvites).mockResolvedValue({
      rows: [
        {
          invite_id: "abc",
          email: "pat@example.com",
          role: "writer",
          created_by: "ann",
          created_at: "2026-12-04T12:00:00Z",
          expires_at: "2026-12-11T12:00:00Z",
        },
      ],
    });
    const user = userEvent.setup();
    render(<OpenInvitations scope={{ org: "dev", namespace: "team" }} version={0} />);
    await user.click(await screen.findByRole("button", { name: "Cancel the invitation to pat@example.com" }));
    expect(cancelInvite).toHaveBeenCalledWith({ org: "dev", namespace: "team" }, "abc");
    await waitFor(() => expect(screen.queryByRole("region", { name: "Open invitations" })).toBeNull());
  });
});

describe("isPersonSpelling", () => {
  it("tells a person from a principal", () => {
    for (const s of ["robin", "pat@example.com", "Pat"]) expect(isPersonSpelling(s)).toBe(true);
    for (const s of ["sa:bot", "group:eng", "user:42", "agent:x", "everyone", "Everyone", "*", "acme/user:1"])
      expect(isPersonSpelling(s)).toBe(false);
  });
});
