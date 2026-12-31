import { Popover } from "@clickhouse/click-ui/Popover";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useStore } from "../lib/state";
import { cleanup, render, screen } from "../test/rtl";
import type { PendingApproval } from "../api";
import { PendingApprovalsList } from "./PendingApprovalsList";

afterEach(() => cleanup());
beforeEach(() => useStore.setState({ identity: { org: "dev", namespace: "team", agent: "dashboard" } }));

const request = (namespace: string, subject: string, has_admin?: boolean, kind = "memory"): PendingApproval => ({
  namespace,
  kind,
  subject,
  requested_role: "writer",
  current_role: "writer",
  pending_since: null,
  has_admin,
});

function renderList(items: PendingApproval[]) {
  return render(
    <Popover open>
      <PendingApprovalsList items={items} repoInfo={{}} refresh={() => {}} close={() => {}} />
    </Popover>,
  );
}

describe("PendingApprovalsList", () => {
  it("says why a request on a namespace nobody administers is shown", () => {
    renderList([
      request("orphan", "bob", false),
      request("team", "carol", true),
      request("old", "dan"),
      request("code-tools", "eve", false, "code"),
    ]);
    const rows = screen.getAllByRole("button", { name: /Review/ });
    expect(rows).toHaveLength(4);
    expect(rows[0]).toHaveTextContent("no admin yet: you may decide it");
    expect(rows[1]).not.toHaveTextContent("no admin");
    expect(rows[2]).not.toHaveTextContent("no admin");
    expect(rows[3]).toHaveTextContent("no maintainer yet: you may decide it");
  });

  it("groups matching branch requests without changing the returned rows", () => {
    const pending = [
      request("first", "sam", true, "code"),
      request("next", "sam", true, "code"),
      request("first", "lee", true, "code"),
      { ...request("last", "sam", true, "code"), requested_role: "admin" as const },
      request("team", "sam"),
    ];
    for (const row of pending) Object.freeze(row);
    const repoInfo = {
      first: { repo: "org/tools", branch: "main" },
      next: { repo: "org/tools", branch: "release" },
      last: { repo: "org/tools", branch: "preview" },
    };
    render(
      <Popover open>
        <PendingApprovalsList items={pending} repoInfo={repoInfo} refresh={() => {}} close={() => {}} />
      </Popover>,
    );
    const rows = screen.getAllByRole("button", { name: /Review/ });
    expect(rows).toHaveLength(4);
    expect(rows[0]).toHaveTextContent("sam asks to read");
    expect(rows[0]).toHaveTextContent("2 branches (main, release)");
    expect(rows[1]).toHaveTextContent("lee asks to read");
    expect(rows[1]).not.toHaveTextContent("branches");
    expect(rows[2]).toHaveTextContent("sam asks to maintain");
    expect(rows[2]).toHaveTextContent("preview");
    expect(rows[3]).toHaveTextContent("sam wants writer on");
    expect(rows[3]).toHaveTextContent("team");
  });

  it("names both queues when nothing waits", () => {
    renderList([]);
    expect(screen.getByText(/Join requests on namespaces you admin show up here/)).toHaveTextContent(
      "those on namespaces nobody administers that you may decide",
    );
  });
});
