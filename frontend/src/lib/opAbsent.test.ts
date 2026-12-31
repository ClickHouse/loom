import { describe, expect, it } from "vitest";
import { ApiError } from "./errors";
import { isOpAbsent } from "./opAbsent";

describe("isOpAbsent: a server without an op is a stated result", () => {
  it("the unknown-op code is absent", () => {
    expect(isOpAbsent(new ApiError({ status: 404, code: "UNKNOWN_OP", message: "no such operation" }))).toBe(true);
  });
  // A replica a release behind answers an op it does not serve with the router's own 404.
  it("a 404 or 405 that carries no code is absent", () => {
    expect(isOpAbsent(new ApiError({ status: 404, message: "Not Found" }))).toBe(true);
    expect(isOpAbsent(new ApiError({ status: 404 }))).toBe(true);
    expect(isOpAbsent(new ApiError({ status: 405, message: "Method Not Allowed" }))).toBe(true);
  });
  // Fails if a 404 an op the server serves answered reads as the op's absence.
  it.each(["ORG_NOT_FOUND", "NAMESPACE_NOT_FOUND", "RESOURCE_NOT_FOUND", "NOT_FOUND", "UNKNOWN_BRANCH"])(
    "a 404 %s is the answer of an op the server serves",
    (code) => {
      expect(isOpAbsent(new ApiError({ status: 404, code, message: "not found" }))).toBe(false);
    },
  );
  it("a refusal, a server error or a network error is not", () => {
    expect(isOpAbsent(new ApiError({ status: 403, code: "AUTH_INSUFFICIENT" }))).toBe(false);
    expect(isOpAbsent(new ApiError({ status: 422, code: "VALIDATION_FAILED" }))).toBe(false);
    expect(isOpAbsent(new ApiError({ status: 500 }))).toBe(false);
    expect(isOpAbsent(new Error("Failed to fetch"))).toBe(false);
  });
});
