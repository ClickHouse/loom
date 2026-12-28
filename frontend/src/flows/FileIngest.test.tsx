/**
 * Who a mail file's threads are for: "For mailbox", over the namespace's mail sources'
 * mailboxes, which sends the mailbox and its mail source, or "Your own thread", which only
 * the uploader reads; with no mail source, only their own and how to add one.
 */
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "../test/rtl";
import { axeViolations } from "../test/axe";
import {
  MAIL_WORDS,
  type MailChoice,
  type MailTarget,
  MailTargetPicker,
  mailAddedLine,
  mailFields,
  mailTargets,
} from "./FileIngest";

const HELP: MailTarget = { mailbox: "help@example.com", mail_source: "help-mail" };
const SALES: MailTarget = { mailbox: "sales@example.com", mail_source: "sales-mail" };

function Picker({ targets, seen }: { targets: MailTarget[]; seen: MailChoice[] }) {
  const [value, setValue] = useState<MailChoice>(null);
  return (
    <main>
      <MailTargetPicker
        targets={targets}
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
    expect(screen.getByRole("radio", { name: MAIL_WORDS.own })).toBeChecked();
    expect(screen.getByText("Only you can read a thread uploaded as your own")).toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: MAIL_WORDS.forMailbox }));
    expect(seen.at(-1)).toEqual(HELP);
    expect(screen.getAllByText("help@example.com (help-mail)").length).toBeGreaterThan(0);
    expect(await axeViolations(document.body)).toEqual([]);
    await user.click(screen.getByRole("radio", { name: MAIL_WORDS.own }));
    expect(seen.at(-1)).toBeNull();
    expect(mailFields(HELP)).toEqual({ mailbox: "help@example.com", mail_source: "help-mail" });
    expect(mailFields(null)).toEqual({});
  });

  it("offers only the uploader's own thread when no mail source names a mailbox", async () => {
    render(<Picker targets={[]} seen={[]} />);
    expect(screen.queryByRole("radio", { name: MAIL_WORDS.forMailbox })).not.toBeInTheDocument();
    expect(
      screen.getByText("To upload a team mailbox's mail, add its mail source first: From a spec, From a table or Push"),
    ).toBeInTheDocument();
    expect(await axeViolations(document.body)).toEqual([]);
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

  it("says how many threads a mail job wrote and what it left out", () => {
    expect(mailAddedLine("mail/help.mbox", { state: "ready", coverage: { threads: 3, not_own: 2 } })).toBe(
      "Added 3 threads from mail/help.mbox (left out: 2 not yours)",
    );
    expect(mailAddedLine("mail/help.mbox", { state: "partial", coverage: { threads: 1, skipped_automated: 1 } })).toBe(
      "Added 1 thread from mail/help.mbox (left out: 1 automated mail only), partial: some threads were not written",
    );
  });
});
