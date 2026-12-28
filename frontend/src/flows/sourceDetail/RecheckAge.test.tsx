/** A source's recheck age in its Access section: whole minutes sent as `recheck_after_s`
 *  seconds alone, nothing sent for an unchanged or malformed value, an age of no whole
 *  number of minutes replaceable, a reloaded age shown, the server's refusal shown in its
 *  words, and a server that ignored the field shown as not applied. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { RECHECK_LABEL, RECHECK_SAVED, SAVE_RECHECK } from "../../lib/knowledgeSources";
import { useStore } from "../../lib/state";
import { axeViolations } from "../../test/axe";
import { ROLE_NAMESPACE, roleState } from "../../test/renderAsRoles";
import { act, cleanup, render, screen } from "../../test/rtl";
import { RecheckAge } from "./RecheckAge";

const UPDATE = "/v1/knowledge.source.update";

type Answer = Record<string, unknown> | [number, unknown];
let answers: Answer[];
const fetchMock = vi.fn(async (path: string, _init: { body: string }) => {
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
  if (path !== UPDATE) return json({ detail: { code: "UNKNOWN_OP", message: "no such operation" } }, 404);
  const next = answers.shift() ?? { name: "handbook" };
  return Array.isArray(next) ? json({ detail: next[1] }, next[0]) : json(next);
});
/** The bodies sent to the update op, without the dashboard's `consumer`. */
const sent = () =>
  fetchMock.mock.calls
    .filter(([path]) => path === UPDATE)
    .map(([, init]) => {
      const { consumer: _consumer, ...body } = JSON.parse(init.body) as Record<string, unknown>;
      return body;
    });
const settle = () => act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));

function shown(seconds = 0) {
  const onSaved = vi.fn();
  const field = (age: number) => (
    <RecheckAge org="dev" namespace={ROLE_NAMESPACE} name="handbook" seconds={age} onSaved={onSaved} />
  );
  const view = render(field(seconds));
  return { onSaved, reload: (age: number) => view.rerender(field(age)), ...view };
}

async function save(minutes: string) {
  const user = userEvent.setup();
  const field = screen.getByLabelText(RECHECK_LABEL);
  await user.clear(field);
  if (minutes) await user.type(field, minutes);
  await user.click(screen.getByRole("button", { name: SAVE_RECHECK }));
  await settle();
}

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

describe("Recheck age", () => {
  // Fails when minutes are sent as seconds unconverted, or the call carries another change.
  it("sends the minutes typed as seconds, alone, and says it was saved", async () => {
    const { onSaved } = shown();
    expect(screen.getByLabelText(RECHECK_LABEL)).toHaveValue("0");
    await save("15");
    expect(sent()).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, name: "handbook", recheck_after_s: 900 }]);
    expect(onSaved).toHaveBeenCalledWith(900);
    expect(screen.getByRole("status")).toHaveTextContent(RECHECK_SAVED);
  });

  it("sends nothing for the age stored or for a value that is no whole number of minutes", async () => {
    const { onSaved } = shown(600);
    expect(screen.getByLabelText(RECHECK_LABEL)).toHaveValue("10");
    await save("10");
    await save("1.5");
    expect(screen.getByText("Type a whole number of minutes.")).toBeInTheDocument();
    await save("");
    expect(sent()).toEqual([]);
    expect(onSaved).not.toHaveBeenCalled();
  });

  // Fails when the rounded minutes shown count as the age stored, so 90 s could never be
  // set to 2 minutes.
  it("sets the minutes shown for an age that is no whole number of minutes", async () => {
    const { onSaved } = shown(90);
    expect(screen.getByLabelText(RECHECK_LABEL)).toHaveValue("2");
    await save("2");
    expect(sent()).toEqual([{ org: "dev", namespace: ROLE_NAMESPACE, name: "handbook", recheck_after_s: 120 }]);
    expect(onSaved).toHaveBeenCalledWith(120);
  });

  it("shows an age the source reloads with", () => {
    const { reload } = shown(600);
    reload(1200);
    expect(screen.getByLabelText(RECHECK_LABEL)).toHaveValue("20");
  });

  it("shows the server's refusal in its words and keeps the age unsaved", async () => {
    answers = [
      [
        422,
        {
          code: "VALIDATION_FAILED",
          message: "recheck_after_s is at most 3600 seconds",
          reason: "recheck_above_bound",
        },
      ],
    ];
    const { onSaved } = shown();
    await save("120");
    expect(screen.getByRole("alert")).toHaveTextContent(/at most 3600 seconds/);
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();
  });

  // Fails when a server a release behind, which stored nothing, reads as saved.
  it("says a server that ignored the age did not apply it", async () => {
    answers = [{ name: "handbook", ignored_args: ["recheck_after_s"] }];
    const { onSaved } = shown();
    await save("15");
    expect(screen.getByRole("alert")).toHaveTextContent(/the recheck age/);
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("has no accessibility violations", async () => {
    const { container } = shown(900);
    expect(await axeViolations(container)).toEqual([]);
  });
});
