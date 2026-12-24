import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { SearchField } from "@clickhouse/click-ui/SearchField";
import type { Identity } from "../api";
import { listKnowledge, searchKnowledge } from "../api/knowledge";
import { listMemories } from "../api/memory";
import type { ItemTarget } from "../api/stewardship";
import { Alert, Chip, Loading } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { errorLine } from "../lib/errorWords";
import { previewValue } from "../lib/format";
import { useMounted } from "../lib/hooks";
import { targetName } from "../lib/stewardship";
import { StewardshipDialog } from "./StewardshipDialog";

type Kind = ItemTarget["kind"];
type Match = { target: ItemTarget; preview: string };
type Position = { offset?: number; cursor?: string };
type Page = { matches: Match[]; next?: Position; hint?: string };
type Result = Page | { error: string };

const LIMIT = 12;

async function memories(id: Identity, query: string, signal: AbortSignal, { offset = 0 }: Position): Promise<Page> {
  const page = await listMemories({ ...id, user_id: "-", session_id: "-" }, LIMIT, {
    fields: ["memory_key", "agent", "user_id", "session_id", "memory_type", "value"],
    previewChars: 160,
    contains: query,
    offset,
    signal,
  });
  const matches = page.entries.flatMap((row) => {
    if (
      row.sensitivity === "high" ||
      row.private ||
      row.private_to ||
      (row.namespace && row.namespace !== id.namespace)
    )
      return [];
    if ((row.user_id || "-") !== "-" || (row.session_id || "-") !== "-") return [];
    return [
      {
        target: { kind: "memory" as const, key: row.memory_key, agent: row.agent || "-" },
        preview: previewValue(row.value, 160),
      },
    ];
  });
  // The server and client can both omit ineligible rows, even an entire page.
  const read = page.rows_read ?? page.entries.length + (page.hiddenProfiles ?? 0);
  if (page.truncated && !read) return { matches, hint: "Loom could not read the next page. Narrow your search." };
  return { matches, next: page.truncated ? { offset: offset + read } : undefined };
}

async function documents(id: Identity, query: string, signal: AbortSignal, { cursor }: Position): Promise<Page> {
  // A path can be absent from the indexed text. Keep one choice per document even
  // when the search returned several passages.
  const [page, hits] = await Promise.all([
    listKnowledge(id, {
      limit: LIMIT,
      fields: ["namespace", "source_uri", "title"],
      cursor,
      uriPrefix: query ? [query] : undefined,
      signal,
    }),
    query && !cursor ? searchKnowledge(id, query, LIMIT, { filters: { words: true }, signal }) : null,
  ]);
  const found = new Map<string, Match>();
  for (const row of [...page.rows, ...(hits?.results ?? [])]) {
    if ("text_owner" in row && row.text_owner?.kind === "source") continue;
    if ("synced_from" in row && row.synced_from && row.synced_from.kind !== "repo_file") continue;
    if (!row.source_uri || (row.namespace && row.namespace !== id.namespace) || found.has(row.source_uri)) continue;
    found.set(row.source_uri, {
      target: { kind: "document", uri: row.source_uri },
      preview: row.title || "",
    });
  }
  const next = page.next_cursor;
  return {
    matches: [...found.values()],
    next: next && next !== cursor ? { cursor: next } : undefined,
    hint:
      hits && hits.results.length >= LIMIT
        ? "Only the top text matches are shown. Search by path to find a specific document."
        : undefined,
  };
}

/** Only the open picker reads candidates. The assignment form reads the latest owner
 * and interval, including for an item already on the list. */
export function ReviewItemPicker({
  identity,
  onClose,
  onSaved,
}: {
  identity: Identity;
  onClose: () => void;
  onSaved: (target: ItemTarget) => void;
}) {
  const [kind, setKind] = useState<Kind>("memory");
  const mounted = useMounted();
  const [text, setText] = useState("");
  const [pages, setPages] = useState<Position[]>([]);
  const position = pages.at(-1);
  const [target, setTarget] = useState<ItemTarget | null>(null);
  const [result, setResult] = useState<Result | null>(null);
  const [retry, setRetry] = useState(0);
  const query = text.trim();
  const isMemory = kind === "memory";
  const tooLong = isMemory && query.length > 200;
  useEffect(() => {
    if (tooLong) return;
    const controller = new AbortController();
    const { signal } = controller;
    setResult(null);
    const timer = window.setTimeout(
      async () => {
        try {
          const page = await (isMemory ? memories : documents)(identity, query, signal, position ?? {});
          if (!signal.aborted) setResult(page);
        } catch (e) {
          if (!signal.aborted) setResult({ error: errorLine(e, { read: true }) });
        }
      },
      query && !position ? 250 : 0,
    );
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [identity, isMemory, query, position, retry, tooLong]);

  if (target)
    return (
      <StewardshipDialog
        org={identity.org}
        namespace={identity.namespace}
        target={target}
        onClose={onClose}
        onChooseAnother={() => setTarget(null)}
        onChanged={() => mounted.current && onSaved(target)}
      />
    );
  const label = isMemory ? "Search shared memories by key or text" : "Search documents by path or text";
  const next = result && "matches" in result ? result.next : undefined;
  const switchKind = (value: Kind) => {
    setPages([]);
    setKind(value);
  };
  return (
    <Modal
      open
      title="Add for review"
      onOpenChange={(open) => !open && onClose()}
      description="Find the item first. Then choose who checks it and how often."
      className="w-full max-w-[560px]"
    >
      <div className="mt-3 flex flex-col gap-3">
        <div className="flex flex-wrap gap-2">
          <Chip label="Memories" selected={isMemory} onClick={() => switchKind("memory")} />
          <Chip label="Documents" selected={!isMemory} onClick={() => switchKind("document")} />
        </div>
        <SearchField
          aria-label={label}
          placeholder={label}
          value={text}
          onChange={(value) => {
            setPages([]);
            setText(value);
          }}
        />
        <p className="m-0 text-sm text-text-muted">
          {isMemory
            ? "Only shared memories qualify. Check the writing agent when keys repeat."
            : "Choose a document this namespace owns. Personal documents and copies from connected sources don’t qualify."}
        </p>
        {tooLong ? (
          <Alert state="danger" role="alert" text="Use up to 200 characters to search for a memory." />
        ) : !result ? (
          <Loading label={isMemory ? "Loading shared memories" : "Loading documents"} />
        ) : "error" in result ? (
          <div className="space-y-2">
            <Alert state="danger" role="alert" text={result.error} />
            <Button type="secondary" htmlType="button" onClick={() => setRetry((n) => n + 1)}>
              Retry
            </Button>
          </div>
        ) : !result.matches.length ? (
          <p className="m-0 text-sm" role="status">
            {next || position || result.hint
              ? "No eligible items on this page."
              : isMemory
                ? "No shared memories found."
                : "No documents found."}
            {query && !next && " Try a different search."}
          </p>
        ) : (
          <ul className="m-0 flex list-none flex-col gap-3 p-0">
            {result.matches.map(({ target: item, preview }) => (
              <li
                key={item.kind === "document" ? item.uri : JSON.stringify([item.agent, item.key])}
                className="min-w-0"
              >
                <Link
                  component="button"
                  type="button"
                  size="md"
                  className="max-w-full break-all text-left"
                  onClick={() => setTarget(item)}
                >
                  {targetName(item)}
                  {item.kind === "memory" && item.agent !== "-" && (
                    <span className="text-text-muted"> · {item.agent}</span>
                  )}
                </Link>
                {preview && <div className="line-clamp-2 break-words text-sm text-text-muted">{preview}</div>}
              </li>
            ))}
          </ul>
        )}
        {!tooLong && result && "matches" in result && result.hint && (
          <p role="status" className="m-0 text-sm text-text-muted">
            {result.hint}
          </p>
        )}
        {!tooLong && (position || next) && (
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="secondary"
              htmlType="button"
              disabled={!position}
              onClick={() => setPages(pages.slice(0, -1))}
            >
              Previous page
            </Button>
            <span role="status" className="text-sm">
              Page {pages.length + 1}
            </span>
            <Button
              type="secondary"
              htmlType="button"
              disabled={!next}
              onClick={() => next && setPages([...pages, next])}
            >
              Next page
            </Button>
          </div>
        )}
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
      </ModalFooter>
    </Modal>
  );
}
