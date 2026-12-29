import { Badge } from "@clickhouse/click-ui/Badge";
import {
  CONTAINER_HEALTH,
  containerLabel,
  containerLine,
  containersShownLine,
  type KnowledgeSourceDetail,
} from "../../lib/knowledgeSources";
import { ListTime } from "../../components/ui/ListTime";
import { SectionHeading } from "../../components/ui";

/** What a source of each kind calls its containers; a Slack source's are channels. A
 *  GitHub source's are its repositories and, when its items select any, its boards. */
const NOUNS: Record<string, { one: string; many: string }> = {
  linear: { one: "Project", many: "Projects" },
  github: { one: "Repository", many: "Repositories" },
};
const BOARDS = { one: "Repository and board", many: "Repositories and boards" };
const CHANNELS = { one: "Channel", many: "Channels" };
/** The prefix of a GitHub board's container id, `board:<owner>/<number>`. */
const BOARD_ID = "board:";

/**
 * A Slack, Linear or GitHub source's channels, projects or repositories and boards, each
 * with its own health, the time every change in it before is in Loom, the code of why it
 * is not ok and its documents given up. The server lists failing and behind ones first and
 * at most 50; a line says how many it left out. Nothing renders for a source without
 * containers or an older server.
 */
export function Containers({ detail }: { detail: KnowledgeSourceDetail }) {
  const containers = detail.sync.containers ?? [];
  if (containers.length === 0) return null;
  const total = Math.max(detail.sync.containers_total ?? 0, containers.length);
  // Each selected board is a container, so `boards` names every one, those past the 50
  // shown too; a board deselected since the last turn is a shown container until it drops.
  const hasBoards =
    detail.kind === "github" && ((detail.boards?.length ?? 0) > 0 || containers.some((c) => c.id.startsWith(BOARD_ID)));
  const noun = hasBoards ? BOARDS : (NOUNS[detail.kind] ?? CHANNELS);
  const more = containersShownLine(containers.length, total);
  return (
    <section className="space-y-2">
      <SectionHeading label={`${noun.one} health`} level={4} count={total} />
      <div className="rounded-lg border border-border overflow-x-auto">
        <table className="native-table text-sm">
          <caption className="sr-only">{`${noun.many} of ${detail.name}`}</caption>
          <thead>
            <tr>
              <th scope="col">Name</th>
              <th scope="col">Health</th>
              <th scope="col">Synced through</th>
              <th scope="col">Error</th>
              <th scope="col">Given up</th>
            </tr>
          </thead>
          <tbody>
            {containers.map((c) => {
              const health = CONTAINER_HEALTH[c.health] ?? { text: c.health, state: "neutral" as const };
              const failing = containerLine(c);
              return (
                <tr key={c.id}>
                  <td className="break-words">{containerLabel(detail.kind, c.name)}</td>
                  <td>
                    <Badge text={health.text} state={health.state} size="sm" ellipsisContent={false} />
                  </td>
                  <td>{c.synced_through ? <ListTime time={c.synced_through} quiet /> : "Not yet"}</td>
                  <td className="break-all font-mono">{c.error}</td>
                  <td className="break-words">{failing}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {more && <p className="m-0 text-xs text-text-muted">{more}</p>}
    </section>
  );
}
