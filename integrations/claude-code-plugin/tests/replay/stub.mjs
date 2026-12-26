// The Loom server of the recall replays. `context.pack` is answered from a list of notes,
// {key, text, by, date} each, or by a real server; any other op gets an empty answer. Every
// request is kept, so a recall that added nothing is counted too.
import http from "node:http";

import { foldTokens } from "../../lib/vocabulary-fold.mjs";

/** The share of a note's words under which it does not answer a query. */
const ABSTAIN_BELOW = 0.2;
/** The confidence of an answer, over the bar of every hook. */
const CONFIDENT = 0.9;

const FUNCTION_WORDS = new Set(
  foldTokens(
    "a an and are as at be before by each every for from has have in into is it its never no not of on one or so " +
      "than that the their then they this to until when where which who with you",
  ),
);
const wordsOf = (text) => new Set(foldTokens(text).filter((word) => !FUNCTION_WORDS.has(word)));

/** A note's line, as the server prints a memory (`_line`, server/memory/domain/evidence_pack.py). */
const lineOf = (cite, { text, by, date }) => `- [${cite} by=human:${by} date=${date}] ${JSON.stringify(text)}`;

/** The pack of a query: the notes by the share of their words that it holds, ties by key. With
 *  `confident` any query is answered, `own` first: then only the hook keeps a wrong note out. */
function packOf({ notes, own, confident }, { query, namespace, top_k: topK, exclude_keys: excluded = [] }) {
  const asked = wordsOf(query);
  const rank = ({ text }) => {
    const words = [...wordsOf(text)];
    return words.filter((word) => asked.has(word)).length / words.length;
  };
  const ranked = [...notes, ...(own ? [own] : [])]
    .filter(({ key }) => !excluded.includes(key))
    .map((note) => ({ note, rank: confident && note === own ? 1 : rank(note) }))
    .sort((a, b) => b.rank - a.rank || (a.note.key < b.note.key ? -1 : 1))
    .slice(0, topK);
  const abstain = !confident && !(ranked[0]?.rank >= ABSTAIN_BELOW);
  const cited = ranked.map(({ note }) => [`memory:${namespace}/${note.key}`, note]);
  const citations = cited.map(([cite]) => cite);
  const rendered = cited.map(([cite, note]) => lineOf(cite, note)).join("\n");
  return {
    blocks: [{ section: "memories", label: "recall.memories", rendered, citations }],
    section_meta: { memories: { abstain, retrieval_confidence: abstain ? 0 : CONFIDENT, citations } },
  };
}

/** The answer of the server at `upstream` to the hook's own request, [status, body]; `signal`
 *  ends the wait for it. */
async function relayed(upstream, { url, headers }, body, signal) {
  const kept = Object.entries(headers).filter(([name]) => /^(?:authorization|content-type|x-loom-.+)$/.test(name));
  try {
    const res = await fetch(`${upstream}${url}`, { method: "POST", headers: Object.fromEntries(kept), body, signal });
    return [res.status, await res.json()];
  } catch (e) {
    return [502, { error: String(e.cause ?? e) }];
  }
}

/** Start the server: `{url, requests, close}`, each request as {op, headers, body, status,
 *  answer}. */
export async function startStub({ notes = [], own = null, confident = false, upstream = "" }) {
  const requests = [];
  const server = http.createServer(async (req, res) => {
    let raw = "";
    for await (const chunk of req) raw += chunk;
    const op = req.url.replace(/^\/v1\//, "");
    const request = { op, headers: req.headers, body: raw ? JSON.parse(raw) : {}, status: 200 };
    requests.push(request);
    let answer = op === "code.repos" ? { repos: [] } : {};
    if (op === "context.pack" && upstream) {
      const gone = new AbortController();
      res.on("close", () => gone.abort());
      [request.status, answer] = await relayed(upstream, req, raw, gone.signal);
    } else if (op === "context.pack") answer = packOf({ notes, own, confident }, request.body);
    request.answer = answer;
    res.writeHead(request.status, { "content-type": "application/json" });
    res.end(JSON.stringify(answer));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    requests,
    async close() {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}
