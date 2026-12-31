/**
 * Who a mail file's threads are for: "For mailbox", over the namespace's mail sources'
 * mailboxes, which sends the mailbox and its mail source, or "Your own thread", which only
 * the uploader reads; with no mailbox to pick, only their own, and how an admin adds a mail
 * source or that only an admin picks a mailbox.
 */
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "../test/rtl";
import { axeViolations } from "../test/axe";
import type { HeldRole } from "../lib/namespaceRole";
import {
  MAIL_UPLOAD_WORDS,
  type MailChoice,
  type MailTarget,
  MailTargetPicker,
  mailAddedLine,
  mailFields,
  mailTargets,
} from "./FileIngest";

const HELP: MailTarget = { mailbox: "help@example.com", mail_source: "help-mail" };
const SALES: MailTarget = { mailbox: "sales@example.com", mail_source: "sales-mail" };

function Picker({
  targets,
  seen,
  role = "admin",
}: {
  targets: MailTarget[];
  seen: MailChoice[];
  role?: HeldRole | null;
}) {
  const [value, setValue] = useState<MailChoice>(null);
  return (
    <main>
      <MailTargetPicker
        targets={targets}
        role={role}
        value={value}
        onChange={(v) => {
          seen.push(v);
          setValue(v);
        }}
      />
    </main>
  );
}

describe("MailTargetPicker", () => {
  afterEach(cleanup);

  it("picks a mailbox of a mail source, or the uploader's own thread", async () => {
    const seen: MailChoice[] = [];
    render(<Picker targets={[HELP, SALES]} seen={seen} />);
    const user = userEvent.setup();
    expect(screen.getByRole("radio", { name: MAIL_UPLOAD_WORDS.own })).toBeChecked();
    expect(screen.getByText("This place's other readers do not see a thread uploaded as your own")).toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: MAIL_UPLOAD_WORDS.forMailbox }));
    expect(seen.at(-1)).toEqual(HELP);
    expect(screen.getAllByText("help@example.com (help-mail)").length).toBeGreaterThan(0);
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("radio", { name: MAIL_UPLOAD_WORDS.own }));
    expect(seen.at(-1)).toBeNull();
    expect(mailFields(HELP)).toEqual({ mailbox: "help@example.com", mail_source: "help-mail" });
    expect(mailFields(null)).toEqual({ own_mail: true });
  });

  it("offers an admin with no mail source their own thread and how to add a mail source", async () => {
    render(<Picker targets={[]} seen={[]} />);
    expect(screen.queryByRole("radio", { name: MAIL_UPLOAD_WORDS.forMailbox })).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "To upload a team mailbox's mail, add its mail source first: Add a source, then Mailbox or list archive",
      ),
    ).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
  });

  it("tells anyone else only an admin picks a mailbox, and says nothing while the role is unknown", async () => {
    for (const role of ["writer", "viewer"] as const) {
      render(<Picker targets={[]} seen={[]} role={role} />);
      expect(
        screen.getByText("Only an admin of this place picks a team mailbox to upload its mail for"),
      ).toBeInTheDocument();
      expect(screen.queryByText(MAIL_UPLOAD_WORDS.noSource)).toBeNull();
      expect(await axeViolations(document.body)).toEqual([]);
      cleanup();
    }
    render(<Picker targets={[]} seen={[]} role={null} />);
    expect(screen.getByRole("radio", { name: MAIL_UPLOAD_WORDS.own })).toBeChecked();
    expect(screen.queryByText(MAIL_UPLOAD_WORDS.noSource)).toBeNull();
    expect(screen.queryByText(MAIL_UPLOAD_WORDS.adminOnly)).toBeNull();
  });
});

describe("mail targets and results", () => {
  it("lists each mail source's mailboxes, by address", () => {
    const sources = [
      { name: "sales-mail", mailboxes: [{ address: "sales@example.com" }] },
      { name: "notes" },
      { name: "help-mail", mailboxes: [{ address: "help@example.com" }] },
    ];
    expect(mailTargets(sources as never)).toEqual([HELP, SALES]);
  });

  it("says how many threads a mail job wrote, what it left out and the bodies it could not read", () => {
    expect(mailAddedLine("mail/help.mbox", { state: "ready", coverage: { threads: 3, not_own: 2 } })).toBe(
      "Added 3 threads from mail/help.mbox (left out: 2 not yours)",
    );
    expect(mailAddedLine("mail/help.mbox", { state: "partial", coverage: { threads: 1, skipped_automated: 1 } })).toBe(
      "Added 1 thread from mail/help.mbox (left out: 1 automated or from senders left out), partial: some threads were not written",
    );
    expect(mailAddedLine("mail/help.mbox", { state: "ready", coverage: { threads: 2, html_unread: 1 } })).toBe(
      "Added 2 threads from mail/help.mbox; 1 message sent only as HTML kept with no body",
    );
  });
});
