import { Popover } from "@clickhouse/click-ui/Popover";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useStore } from "../lib/state";
import { cleanup, render, screen } from "../test/rtl";
import { type AdminPending, PendingApprovalsList } from "./PendingApprovalsList";

afterEach(() => cleanup());
beforeEach(() => useStore.setState({ identity: { org: "dev", namespace: "team", agent: "dashboard" } }));

const request = (namespace: string, subject: string, has_admin?: boolean): AdminPending => ({
  namespace,
  kind: "memory",
  subject,
  requested_role: "writer",
  current_role: "writer",
  pending_since: null,
  has_admin,
});

function renderList(items: AdminPending[]) {
  return render(
    <Popover open>
      <PendingApprovalsList items={items} repoInfo={{}} refresh={() => {}} close={() => {}} />
    </Popover>,
  );
}

describe("PendingApprovalsList", () => {
  it("says why an org admin sees a request on a namespace nobody administers", () => {
    renderList([request("orphan", "bob", false), request("team", "carol", true), request("old", "dan")]);
    const rows = screen.getAllByRole("button", { name: /Review/ });
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("no admin: org admins decide");
    expect(rows[1]).not.toHaveTextContent("no admin");
    expect(rows[2]).not.toHaveTextContent("no admin");
  });
});
