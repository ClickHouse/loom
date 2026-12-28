// The fold of team vocabulary names and text, version 1: the rules of the server's
// server/identity/domain/vocabulary_fold.py, which the term matcher (lib/vocabulary.mjs)
// applies to a prompt so that it meets the keys the server folded. Both are held to
// tests/fixtures/vocabulary-fold.json, so a change to a rule or a list here is a change
// there first.
//
// Text is read by code point, as Python reads a str, and case is Unicode's Uppercase
// and Lowercase properties, which `str.isupper` and `str.islower` test on one character.

export const FOLD_VERSION = 1;

// Words ending in `s` that are not plurals.
const INVARIANT_S = new Set([
  "news",
  "lens",
  "means",
  "series",
  "species",
  "analytics",
  "physics",
  "economics",
  "mathematics",
  "logistics",
  "alias",
  "atlas",
  "bias",
  "canvas",
  "chaos",
  "cosmos",
  "ethos",
  "kudos",
]);

// The plurals the `ies`, `ches` and `uses` rules fold to another word, with their singular.
const PLURALS = new Map([
  ["caches", "cache"],
  ["niches", "niche"],
  ["headaches", "headache"],
  ["avalanches", "avalanche"],
  ["houses", "house"],
  ["warehouses", "warehouse"],
  ["causes", "cause"],
  ["clauses", "clause"],
  ["uses", "use"],
  ["reuses", "reuse"],
  ["misuses", "misuse"],
  ["pauses", "pause"],
  ["excuses", "excuse"],
  ["fuses", "fuse"],
  ["abuses", "abuse"],
  ["spouses", "spouse"],
  ["cookies", "cookie"],
  ["movies", "movie"],
  ["zombies", "zombie"],
  ["rookies", "rookie"],
  ["calories", "calorie"],
  ["selfies", "selfie"],
  ["brownies", "brownie"],
  ["smoothies", "smoothie"],
  ["aliases", "alias"],
  ["atlases", "atlas"],
  ["biases", "bias"],
  ["canvases", "canvas"],
  ["quizzes", "quiz"],
]);

const ES_PLURALS = ["sses", "uses", "xes", "ches", "shes"];
const S_SINGULARS = ["ss", "us", "is"];

const LETTER = /^\p{L}$/u;
const DIGIT_OR_NUMBER = /^\p{N}$/u;
export const isUpper = (c) => /^\p{Uppercase}$/u.test(c);
export const isLower = (c) => /^\p{Lowercase}$/u.test(c);
export const isLetter = (c) => LETTER.test(c);

/** "l" a letter, "d" a digit, "" anything else: a separator. */
function kind(c) {
  if (LETTER.test(c)) return "l";
  return DIGIT_OR_NUMBER.test(c) ? "d" : "";
}

/** Whether a lowercase letter that is not a plural's lone `s` closing the letters
 *  stands at `at`: in `HTTPServer` the `e` makes `S` start a word, in `APIs` the `s`
 *  does not. */
function startsWord(chars, at) {
  if (at >= chars.length || !isLower(chars[at])) return false;
  return chars[at] !== "s" || (at + 1 < chars.length && isLetter(chars[at + 1]));
}

/** Python's `str.isupper` on a string: no lowercase or titlecase letter, and one
 *  uppercase at least. */
function allUpper(chars) {
  let upper = false;
  for (const c of chars) {
    if (isLower(c) || /^\p{Lt}$/u.test(c)) return false;
    upper ||= isUpper(c);
  }
  return upper;
}

/** One subtoken lowercased, an acronym's plural `s` dropped (`APIs`, `IDs`). */
function lowered(chars) {
  const raw = chars.length > 2 && chars.at(-1) === "s" && allUpper(chars.slice(0, -1)) ? chars.slice(0, -1) : chars;
  return raw.join("").toLowerCase();
}

/** The lowercased subtokens of `word`: split at each character that is not a letter or
 *  a digit, at lower to upper (`billingAccount`), before the last capital of an acronym
 *  that starts a word (`HTTPServer`, but not `APIs`), and between a letter and a digit
 *  (`v2Api`). */
export function subtokens(word) {
  const chars = Array.from(word);
  const out = [];
  let start = -1;
  chars.forEach((c, i) => {
    const k = kind(c);
    if (!k) {
      if (start >= 0) out.push(lowered(chars.slice(start, i)));
      start = -1;
      return;
    }
    if (start < 0) {
      start = i;
      return;
    }
    const prev = chars[i - 1];
    const split =
      k !== kind(prev) || (isLower(prev) && isUpper(c)) || (isUpper(prev) && isUpper(c) && startsWord(chars, i + 1));
    if (split) {
      out.push(lowered(chars.slice(start, i)));
      start = i;
    }
  });
  if (start >= 0) out.push(lowered(chars.slice(start)));
  return out;
}

/** The singular of one lowercased subtoken, by the first rule that applies. */
export function singular(token) {
  if (Array.from(token).length <= 3 || INVARIANT_S.has(token)) return token;
  const listed = PLURALS.get(token);
  if (listed !== undefined) return listed;
  if (token.endsWith("ies") && Array.from(token).length >= 5) return `${token.slice(0, -3)}y`;
  if (ES_PLURALS.some((end) => token.endsWith(end))) return token.slice(0, -2);
  if (S_SINGULARS.some((end) => token.endsWith(end))) return token;
  return token.endsWith("s") ? token.slice(0, -1) : token;
}

/** Every subtoken of `text`, NFKC-normalised first, singularised: `sales_orders`,
 *  "sales orders", `SalesOrder` and "Sales-Order" all give ["sale", "order"]. */
export function foldTokens(text) {
  return subtokens(String(text).normalize("NFKC")).map(singular);
}
