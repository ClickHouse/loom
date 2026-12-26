import { describe, expect, it } from "vitest";
import { LoomError, ValidationError } from "../errors.js";
import { writeFromOutside } from "./outside.js";

const UNDECLARED = { code: "VALIDATION_FAILED", reason: "derivation_required", namespaces: [] };

/** A send refused with `error` while it declares no `labels`, and stored once it does: the bodies sent. */
function refusing(error: Error) {
  const sent: Array<Record<string, unknown>> = [];
  const send = async (body: Record<string, unknown>) => {
    sent.push(body);
    if (!("labels" in body)) throw error;
    return { version: 1 };
  };
  return { sent, send };
}

describe("writeFromOutside", () => {
  it("sends a write refused for declaring nothing after reading nothing once more with labels: []", async () => {
    const { sent, send } = refusing(new ValidationError("refused", { status: 422, detail: UNDECLARED }));
    expect(await writeFromOutside({ memory_key: "k", value: "v" }, send)).toEqual({ version: 1 });
    expect(sent).toEqual([
      { memory_key: "k", value: "v" },
      { memory_key: "k", value: "v", labels: [] },
    ]);
  });

  it.each([
    [
      "names the namespaces the run read",
      new ValidationError("refused", { detail: { ...UNDECLARED, namespaces: ["r1"] } }),
    ],
    [
      "names the setting it rests on",
      new ValidationError("refused", { detail: { ...UNDECLARED, setting: "label_person_writes" } }),
    ],
    [
      "has another reason",
      new ValidationError("refused", { detail: { code: "VALIDATION_FAILED", reason: "label_shadow" } }),
    ],
    ["is not a validation error", new LoomError("busy", { status: 503, detail: { reason: "derivation_required" } })],
  ])("raises a refusal that %s, sending nothing more", async (_, error) => {
    const { sent, send } = refusing(error);
    await expect(writeFromOutside({ memory_key: "k" }, send)).rejects.toBe(error);
    expect(sent).toEqual([{ memory_key: "k" }]);
  });
});
