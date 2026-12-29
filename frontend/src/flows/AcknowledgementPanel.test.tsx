/**
 * The acknowledgement a mail source takes lists each mailbox it reads with the people its
 * worker last listed as reading it and the threads the source holds from it; a mailbox
 * not yet listed in full shows no member count, and the threads that name none of its
 * mailboxes are counted below the table.
 */
import { describe, expect, it } from "vitest";
import type { SourceExposure } from "../lib/knowledgeSources";
import { render, screen, within } from "../test/rtl";
import { AcknowledgementPanel } from "./AcknowledgementPanel";

const MAIL: SourceExposure = {
  roots: [
    { id: "support@acme.example.com", title: "", kind: "mailbox", items: 1204, members: 12 },
    { id: "sales@acme.example.com", title: "", kind: "mailbox", items: 0, members: null },
  ],
  more_roots: 0,
  other: 0,
  counted: 1204,
  complete: true,
};

describe("AcknowledgementPanel", () => {
  it("lists a mail source's mailboxes with their members and threads", () => {
    render(
      <AcknowledgementPanel exposure={MAIL} readerCount={40} noun="mail source" checked={false} onChange={() => {}} />,
    );
    const table = screen.getByRole("table", { name: "The mailboxes this source reads" });
    const rows = within(table).getAllByRole("row");
    expect(rows.map((r) => r.textContent)).toEqual([
      "MailboxMembersThreads",
      "support@acme.example.com121,204",
      "sales@acme.example.comNot listed yet0",
    ]);
    expect(screen.queryByText(/that name none of these mailboxes/)).toBeNull();
  });

  it("counts the threads that name none of a mail source's mailboxes", () => {
    render(
      <AcknowledgementPanel
        exposure={{ ...MAIL, other: 3, counted: 1207 }}
        readerCount={40}
        noun="mail source"
        checked={false}
        onChange={() => {}}
      />,
    );
    expect(screen.getByText("3 threads that name none of these mailboxes")).toBeInTheDocument();
  });
});
