/**
 * The canonical JSON form both SDKs hash (the twin of the Python SDK's
 * `loom._canonical_json`): keys in code point order at every depth, no whitespace and
 * characters as they are.
 */

type IsRawJson = (value: unknown) => boolean;
const isRawJson = (JSON as unknown as { isRawJSON?: IsRawJson }).isRawJSON ?? (() => false);

/**
 * `value` as JSON with every object's keys sorted by code point, no whitespace and
 * characters as they are: the form a toolset listing's hash and a publication part's
 * digest are taken over, as the Python SDK prints it. A value with `toJSON` prints as
 * what that returns, and a number as `JSON.stringify` prints it, or as written when it
 * was parsed keeping its text (`JSON.rawJSON`).
 */
export function canonicalJson(value: unknown): string {
  if (value !== null && typeof value === "object" && typeof (value as { toJSON?: unknown }).toJSON === "function")
    return canonicalJson((value as { toJSON: () => unknown }).toJSON());
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  if (value !== null && typeof value === "object" && !isRawJson(value)) {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj)
      .filter((k) => obj[k] !== undefined)
      .sort(byCodePoint);
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(obj[k])}`).join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}

/** Order two strings by code point, as Python does; `sort()` compares UTF-16 units. */
export function byCodePoint(a: string, b: string): number {
  for (let i = 0; i < a.length && i < b.length; ) {
    const x = a.codePointAt(i) ?? 0;
    const y = b.codePointAt(i) ?? 0;
    if (x !== y) return x - y;
    i += x > 0xffff ? 2 : 1;
  }
  return a.length - b.length;
}
