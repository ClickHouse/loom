// Whether a prompt starts another topic than the session's prompts before it: the gate of
// the recall mode `topic` (hooks/loom-prompt-recall.mjs). A pure function of the prompt and
// a small state: no file, no clock, no request. The state holds 8-hex hashes of words and
// of file names, never a word.
//
// Three rules, the first that holds:
//   cue    the prompt says so ("next: ...", "unrelated: ...") and half its specific terms are new
//   path   it names a file the session did not name, read or edit, with two new terms
//   words  English prose of seven words or more, 60% of its specific terms new, three at least
// `path` and `words` never hold for a prompt that points back ("fix it"), steers ("use ...
// instead") or opens with a file ("src/a.py has the loop"), as an answer does: a missed
// change costs one recall, a recall on a follow-up costs its context.

import { createHash } from "node:crypto";
import { foldTokens } from "./vocabulary-fold.mjs";

/** The characters of a prompt a recall sends (QUERY_CHARS, lib/prompt-recall.mjs). */
export const READ_CHARS = 2000;
/** The hashes kept, the newest: at most 9 KB of state. */
export const TERMS_MAX = 300;
export const PATHS_MAX = 400;
/** The recalls of a session after its first one that may add records, those that may be
 *  asked, and the prompts between a recall and one by rule `words`. */
export const ADDED_MAX = 4;
export const ASKED_MAX = 8;
export const SPACING = 2;

// Function words no other common language shares: rule `words` needs one in twelve words.
const ENGLISH = new Set(
  `the and to of for with that from when this my our we you should how what why where which not can does are it
 into after before there have has need want let please`.split(/\s+/),
);
// Folded as the prompt's own words are: "does" is "doe".
const folded = (words) => new Set(foldTokens(words));
const STOP =
  folded(`${[...ENGLISH].join(" ")} about above again against all also any because been being below between both but
 cannot could did doing done down during each else even ever every few further get got give gave had having her here him his its just
 like look made make many may maybe might more most much must never now off once one only other out over own put rather really same say
 said see seem set shall she show since some still such take tell than their them then these they thing think those through too under
 until upon use used using very via was way well went were while who will within without would yes yet your first second last next new
 old good bad right wrong sure okay thank great actually already another anything everything nothing something instead keep know come
 goes going back start end long short big small different issue question separate unrelated switch move topic two`);
// Words every coding prompt has: they tell no topic from another.
const GENERIC =
  folded(`add app application apply argument array assert branch break broken bug build call change check class clean code
 command comment commit compile config configuration console copy crash create current data debug default delete dependency directory doc
 document documentation edit error example exception existing expected fail failed failing failure feature field file find fix flag flaky
 folder format function handle handler helper implement import improve input install item job key line lint list local log main merge
 message method missing mock module name number object open option output package param parameter parse pass patch path plan print problem
 project pull push read refactor release remove rename replace repo repository request response result return review rewrite rule run save
 script section server service setting simple step string style support task test text time tool type update upgrade user value variable
 version warning word work write wrote`);

const CUE =
  /^(?:(?:ok(?:ay)?|now|alright|great|thanks|cool|perfect|good|done|and|so)[\s,.!:;-]+){0,3}(?:next\s*[,:]|next up\b|next\s+(?:task|thing|item|topic|issue|question|one)\b|another\s+(?:issue|question|task|topic|bug|problem)\s*[:,.]|(?:(?:a|an|one|another)\s+)?(?:separate|different|unrelated)\s+(?:issue|question|task|topic|thing|bug|problem|matter|note)\b|(?:completely |totally )?unrelated\b|new (?:task|topic|issue)\b|switch(?:ing)?(?: over)? to\b|let['’]?s (?:switch|move on|go back)\b|mov(?:e|ing) on(?: to)?\b|back to\b|on an? (?:different|separate|unrelated)\b)/i;
const BACK =
  /\b(?:it|its|this|that|these|those|them|they|same|ones?|you (?:said|mentioned|suggested|proposed)|option \w|the (?:last|other|previous|above) (?:one|change|step|error|fix))\b/i;
const STEER =
  /^(?:ok|okay|yes|yep|no|nope|hmm|sure|also|and|but|so|then|now|try|use|keep|make|put|skip|mention|don['’]?t|do not|revert|undo|same|instead|wait|actually|what about|how about|how much|which|why (?:is|does|did) (?:it|that|this|the)|the|too|is|are|does|did|was|were|has|rename|inline|wrap|assume|return|call|measure|cache|batch|sort|group|round|add (?:(?:an?|some|more|another|the) )?(?:\w+ )?(?:tests?|specs?|cases?|stor(?:y|ies)))\b/i;
// A file's last part has a known extension or is a known name, so none of these is one: a
// pair (read/write), a branch (origin/main), a route (/api/orders), a script (./gradlew),
// a library (Next.js).
const PATH =
  /(?<![\w/@.:+-])(?!(?:next|node|nuxt|vue|react|express|three|d3|chart)\.js\b)(?:~\/|\/)?(?:[\w@.+-]+\/)*(?:(?:Make|Docker|Container|Jenkins|Proc|Gem|Rake|Just)file|CODEOWNERS|[\w@+-][\w@.+-]*\.(?:py|pyi|ipynb|js|mjs|cjs|jsx|ts|mts|tsx|go|rs|java|kt|kts|gradle|rb|php|c|cc|cpp|cxx|h|hh|hpp|cs|swift|scala|lua|dart|exs?|sh|bash|ps1|sql|ya?ml|toml|jsonl?|xml|csv|md|rst|txt|css|scss|html|vue|svelte|graphql|prisma|tf|hcl|proto|ini|cfg|conf))(?![\w/(-])/gi;

/** What a session's log keeps of a word or a path: 8 hex of its hash. */
export const hash8 = (text) => createHash("sha1").update(text).digest("hex").slice(0, 8);

// What follows the "at " of a stack frame, to the end of its line: people open one with "at
// most two", and may end it in a place ("at startup it hangs, see src/boot.py:88").
const FRAME = [
  /(?:async )?\S+:\d+/, // Node and Rust: a place alone
  /(?:(?:async|new|(?:\S+\.)?[gs]et) )?\S+ (?:\[as \S+\] )?\((?:.*:\d+|<anonymous>|index \d+)\)/, // Node
  /[^\s(]+\([^()\n]*\)(?: in .*:line \d+)?/, // Java and .NET, with or without the place
  /\S+ \([^()\n]*\) [[<]0x[\da-fx+ ]+[\]>] in .*:\d+/, // Mono and Unity
  /[^(\n]*[^\s(]\([^\s()]+:\d+\)/, // a Kotlin test's name has spaces
]
  .map(({ source }) => source)
  .join("|");
// A line a tool printed: a place in a file, a stack frame (a Java logger adds the jar, Node
// the "{" of the error's fields), a test runner's or a logger's mark. A summary's count is
// followed by another one or a time: people write "3 failed payments".
const PRINTED = new RegExp(
  String.raw`^[ \t]*(?:[\w./@-]+:\d+[:)]|at (?:${FRAME})(?:[ \t]+(?:~?\[\S*\]|\{))?[ \t]*$|File ".*", line \d|E {2,}\S|-->|\d+ (?:failing|failed|passing|passed)(?=[ \t]*(?:$|[,(][ \t]*\d|in \d))|(?:FAILED|FAIL|PASSED|ERROR|WARN|WARNING|INFO|Traceback)[ :]).*(?:\n.*\S.*)*`,
  "gm",
);
/** What was typed: no fenced block, quoted line, link or output, which runs from a PRINTED
 *  line to the next empty one. */
const typed = (text) =>
  text
    .replace(/^[ \t]*(```|~~~)[\s\S]*?(?:^[ \t]*\1[ \t]*$|$(?![\s\S]))/gm, " ")
    .replace(/^[ \t]*>.*$/gm, " ")
    .replace(PRINTED, " ")
    .replace(/https?:\/\/\S+/g, " ")
    .trim();

/** A path's keys: its file name, then its last two parts, each hashed. A prompt's path is
 *  looked up by its last key, so `billing/export.py` is not the read `reports/export.py`.
 *  An `@` before it is how a prompt mentions a file, so no part keeps one (`@types/`). */
export function pathKeys(file) {
  const parts = file
    .toLowerCase()
    .split(/[\\/]@*|^@+/)
    .filter((part) => part && !/^(?:~|\.{1,2})$/.test(part));
  return [parts.slice(-1), parts.slice(-2)]
    .filter((key, i) => key.length === i + 1)
    .map((key) => hash8(`p:${key.join("/")}`));
}

/** The hashes of `text`'s specific terms, each once: tokens of three letters or more
 *  (foldTokens) that are no number, no function word and no word of every coding prompt. */
function specificTerms(text) {
  const terms = [...new Set(foldTokens(text))].filter(
    (term) => term.length > 2 && !/^\d+$/.test(term) && !STOP.has(term) && !GENERIC.has(term),
  );
  return terms.map(hash8);
}

/** The state of a session with no prompt yet. `terms` and `paths` are hashes, newest last;
 *  `prompts` counts the prompts read; `asked` and `added` the recalls after the first and
 *  those that added records; `at` is `prompts` at the last recall, `askedMs` its time. The
 *  caller keeps the last four (hooks/loom-prompt-recall.mjs). */
export const newTopic = () => ({ terms: [], paths: [], prompts: 0, asked: 0, added: 0, at: 0, askedMs: 0 });

/** Read the session's next prompt: `{fire, why, state}`, whether memory is due a recall for
 *  it, the rule that says so (`cue`, `path`, `words`, or `compaction`) or the reason it is
 *  not (`same_topic`, `limit`, `asked`, `too_soon`), and the state with the prompt's terms.
 *  `seenPaths()` gives the path keys of the files the session read or edited, asked only
 *  for a prompt that names a file; `fresh`: a compaction took out what was recalled. */
export function topicStep(prompt, state, { seenPaths = () => [], fresh = false } = {}) {
  const text = typed(String(prompt || "").slice(0, READ_CHARS));
  const files = [...text.matchAll(PATH)];
  const paths = [...new Set(files.map(([file]) => file))].map(pathKeys);
  const bare = text.replace(PATH, " ");
  const terms = specificTerms(bare);
  const had = new Set(state.terms);
  const news = terms.filter((term) => !had.has(term)).length;
  const share = terms.length ? news / terms.length : 0;
  const known = new Set(paths.length ? [...state.paths, ...seenPaths()] : []);
  const newPath = paths.some((keys) => !known.has(keys.at(-1)));

  const said = text.split(/\s+/).filter((word) => /[\p{L}\p{N}]/u.test(word));
  const common = said.filter((word) => ENGLISH.has(word.toLowerCase().replace(/[^a-z]/g, ""))).length;
  const latin = (text.match(/[a-z]/gi)?.length || 0) > 0.95 * (text.match(/\p{L}/gu)?.length || 0);
  const english = latin && common * 12 >= Math.min(said.length, 60);
  // A quote mark may stand before the file.
  const follows = BACK.test(bare) || STEER.test(text) || files[0]?.index < 2;

  let rule = "";
  // The cue itself is the English.
  if (latin && CUE.test(text) && news >= 1 && share >= 0.5) rule = "cue";
  else if (newPath && news >= 2 && !follows) rule = "path";
  else if (english && said.length >= 7 && news >= 3 && share >= 0.6 && !follows) rule = "words";

  let why = rule || "same_topic";
  if (fresh) why = "compaction";
  else if (rule && state.added >= ADDED_MAX) why = "limit";
  else if (rule && state.asked >= ASKED_MAX) why = "asked";
  else if (rule === "words" && state.prompts - state.at < SPACING) why = "too_soon";

  const now = new Set(terms);
  const named = new Set(paths.flat());
  return {
    fire: fresh || (rule !== "" && why === rule),
    why,
    state: {
      ...state,
      prompts: state.prompts + 1,
      terms: [...state.terms.filter((term) => !now.has(term)), ...terms].slice(-TERMS_MAX),
      paths: [...state.paths.filter((key) => !named.has(key)), ...named].slice(-PATHS_MAX),
    },
  };
}

/** `state` once memory is asked for the prompt it was just given, at `now`. The first
 *  recall and one after a compaction are not `counted` toward ASKED_MAX. */
export const askedTopic = (state, { counted, now }) => ({
  ...state,
  at: state.prompts,
  askedMs: now,
  asked: state.asked + (counted ? 1 : 0),
});
