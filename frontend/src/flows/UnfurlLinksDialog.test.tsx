/** The Unfurl links dialog: opened on the option as stored, it saves the whole option with
 *  what was changed, so a save of one limit keeps the key patterns and the other limits; an
 *  empty limit sends null and each shows this deployment's limit as its placeholder and
 *  maximum; no host turns unfurl off; the server's refusal of a host, a limit or a key
 *  pattern shows under its field; and a server that ignored the field shows as not applied. */
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { UnfurlStoredView } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { axeViolations } from "../test/axe";
import { ROLE_NAMESPACE, roleState } from "../test/renderAsRoles";
import { act, cleanup, render, screen } from "../test/rtl";
import { UnfurlLinksDialog } from "./UnfurlLinksDialog";

const UPDATE = "/v1/knowledge.source.update";
const LIMITS = { per_item: 3, timeout_s: 10, max_chars: 10000 };
const STORED: UnfurlStoredView = {
  hosts: ["docs.example.com"],
  per_item: 2,
  timeout_s: null,
  max_chars: null,
  key_patterns: ["/s/[a-z]+", "token="],
};

type Answer = Record<string, unknown> | [number, unknown];
let answers: Answer[];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path !== UPDATE) return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  const next = answers.shift() ?? { name: "wiki" };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === UPDATE)
    .map(([, init]) => {
      const {
        consumer: _consumer,
        org: _org,
        namespace: _ns,
        name: _name,
        ...body
      } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

function opened(stored: UnfurlStoredView | null = STORED) {
  const onSaved = vi.fn();
  const onClose = vi.fn();
  const view = render(
    <UnfurlLinksDialog
      org="dev"
      namespace={ROLE_NAMESPACE}
      name="wiki"
      stored={stored}
      limits={LIMITS}
      onSaved={onSaved}
      onClose={onClose}
    />,
  );
  return { onSaved, onClose, ...view };
}

const save = async () => {
  await userEvent.click(screen.getByRole("button", { name: "Save" }));
  await settle();
};

beforeEach(() => {
  vi.clearAllMocks();
  answers = [];
  useStore.setState(roleState("admin"));
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Unfurl links", () => {
  // Fails when a save of one limit sends it alone, which the server stores whole, so the
  // key patterns or another limit would be dropped.
  it("saves the whole option with the one limit changed", async () => {
    const { onSaved, onClose, baseElement } = opened();
    expect(await axeViolations(baseElement)).toEqual([]);
    const perItem = screen.getByLabelText("Links quoted per item");
    await userEvent.clear(perItem);
    await userEvent.type(perItem, "3");
    await save();
    expect(sent()).toEqual([
      {
        unfurl: {
          hosts: ["docs.example.com"],
          per_item: 3,
          timeout_s: null,
          max_chars: null,
          key_patterns: ["/s/[a-z]+", "token="],
        },
      },
    ]);
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  // Fails when a limit field does not show this deployment's limit, or does not hold it
  // as its maximum.
  it("shows each deployment limit as its placeholder and maximum", () => {
    opened(null);
    const timeout = screen.getByLabelText("Seconds one item's fetches may take");
    expect(timeout).toHaveAttribute("placeholder", "10 (this deployment's limit)");
    expect(timeout).toHaveAttribute("max", "10");
    expect(timeout).toHaveValue(null);
  });

  // Fails when a save with no host sends anything but the hosts.
  it("turns unfurl off with no host", async () => {
    opened();
    await userEvent.clear(screen.getByLabelText("Unfurl hosts, one per line"));
    await save();
    expect(sent()).toEqual([{ unfurl: { hosts: [] } }]);
  });

  // Fails when a host the outbound allowlist refuses is not named under the hosts.
  it("shows the server's refusal of a host under the hosts", async () => {
    answers = [
      [
        422,
        {
          code: "VALIDATION_FAILED",
          message: "Not saved: wiki.example.com is not on this deployment's outbound host allowlist.",
          reason: "host_not_allowlisted",
          field: "unfurl.hosts[1]",
        },
      ],
    ];
    const { onSaved } = opened();
    await userEvent.type(screen.getByLabelText("Unfurl hosts, one per line"), "\nwiki.example.com");
    await save();
    expect(screen.getByLabelText("Unfurl hosts, one per line")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText(/wiki\.example\.com is not on this deployment's outbound host allowlist/)).toBeVisible();
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when a key pattern RE2 refuses is not named under the key patterns.
  it("shows the server's refusal of a key pattern under the key patterns", async () => {
    answers = [
      [
        422,
        {
          code: "VALIDATION_FAILED",
          message: "Not saved: unfurl.key_patterns[2]: pattern is not a valid RE2 regular expression.",
          field: "unfurl.key_patterns[2]",
        },
      ],
    ];
    const { onSaved } = opened();
    await userEvent.type(screen.getByLabelText("Key patterns, one per line"), "\n(");
    await save();
    expect(screen.getByLabelText("Key patterns, one per line")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText("Unfurl hosts, one per line")).not.toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText(/not a valid RE2 regular expression/)).toBeVisible();
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when a server a release behind, which ignored the field, reads as saved.
  it("shows an ignored option as not applied", async () => {
    answers = [{ name: "wiki", ignored_args: ["unfurl"] }];
    const { onSaved } = opened();
    await save();
    expect(screen.getByRole("alert")).toHaveTextContent(/unfurl setting/);
    expect(onSaved).not.toHaveBeenCalled();
  });
});
