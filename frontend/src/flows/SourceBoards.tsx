import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  BOARD_PROPOSAL_HELP,
  boardKey,
  boardNumber,
  boardStatusWords,
  repositoryOf,
  type KnowledgeSourceBoard,
  type KnowledgeSourceProposedBoard,
} from "../lib/sourceBoards";
import { fmtInt } from "../lib/format";

/** A github source's boards as knowledge.source.inspect answered them. */
export interface BoardsKnown {
  boards: KnowledgeSourceBoard[];
  proposed: KnowledgeSourceProposedBoard[];
  capped: number;
}

/** One board's checkbox label: its title and number, then whether it is read, new or
 *  proposed. */
function boardLabel(
  n: number,
  view: KnowledgeSourceBoard | undefined,
  proposal: KnowledgeSourceProposedBoard | undefined,
  stored: boolean,
): string {
  const title = view?.title || proposal?.title || "Board";
  const state = stored
    ? boardStatusWords(view ?? { status: "pending", error: "" })
    : proposal
      ? `proposed by the rule ${proposal.rule}`
      : "added here";
  return `${title} #${n} · ${state}`;
}

/** A github repository item's boards: those it selects, with their titles and statuses, the
 *  boards the source's rules propose for its owner, and another board by its number. A
 *  board left unticked is not read once saved. */
export function BoardsField({
  repository,
  owner,
  stored,
  chosen,
  known,
  onChange,
}: {
  repository: string;
  owner: string;
  stored: number[];
  chosen: number[];
  known: BoardsKnown | null;
  onChange: (chosen: number[]) => void;
}) {
  const [another, setAnother] = useState("");
  const typed = boardNumber(another);
  const views = new Map((known?.boards ?? []).map((b) => [b.board, b]));
  const proposals = new Map(
    (known?.proposed ?? []).filter((p) => p.owner === owner.toLowerCase()).map((p) => [p.number, p]),
  );
  const numbers = [...new Set([...stored, ...chosen, ...proposals.keys()])].sort((a, b) => a - b);
  const add = () => {
    if (typed === null || chosen.includes(typed)) return;
    onChange([...chosen, typed]);
    setAnother("");
  };
  return (
    <fieldset aria-label={`Boards of ${repository}`} className="ml-6 space-y-1">
      <p className="text-xs font-medium">Boards</p>
      {numbers.map((n) => (
        <Checkbox
          key={n}
          label={boardLabel(n, views.get(boardKey(owner, n)), proposals.get(n), stored.includes(n))}
          checked={chosen.includes(n)}
          onCheckedChange={() => onChange(chosen.includes(n) ? chosen.filter((m) => m !== n) : [...chosen, n])}
        />
      ))}
      <div className="flex items-end gap-2">
        <div className="w-40">
          <TextField
            label="Another board number"
            inputMode="numeric"
            autoComplete="off"
            value={another}
            onChange={setAnother}
          />
        </div>
        <Button type="secondary" htmlType="button" disabled={typed === null || chosen.includes(typed)} onClick={add}>
          Add board
        </Button>
      </div>
    </fieldset>
  );
}

/** A github source's board rules, one title pattern per line. */
export function BoardRulesField({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  return (
    <div>
      <TextAreaField
        id="source-board-rules"
        label="Board rules (one title pattern per line)"
        rows={3}
        value={value}
        onChange={onChange}
        aria-describedby="source-board-rules-help"
      />
      <p id="source-board-rules-help" className="mt-1 text-xs text-text-muted">
        The open boards of the repositories' owners whose titles match a rule are proposed below, and none is read until
        it is approved. A * matches any characters.
      </p>
    </div>
  );
}

/** The boards a github source's rules propose, each with its title, owner, number and rule,
 *  and an Approve that adds it to the first repository item of its owner. */
export function ProposedBoards({
  proposed,
  capped,
  items,
  blocked,
  onApprove,
}: {
  proposed: KnowledgeSourceProposedBoard[];
  capped: number;
  items: readonly Record<string, unknown>[];
  /** Why no board is approved now; "" when one may be. */
  blocked: string;
  onApprove: (board: KnowledgeSourceProposedBoard) => void;
}) {
  return (
    <section aria-labelledby="source-proposed-boards" className="space-y-2">
      <h3 id="source-proposed-boards" className="text-sm font-medium">
        Proposed boards
      </h3>
      {proposed.length ? (
        <ul className="space-y-2 text-sm">
          {proposed.map((p) => {
            const key = boardKey(p.owner, p.number);
            const missing = repositoryOf(items, p.owner) < 0 ? `Add a repository of ${p.owner} first` : "";
            const noteId = `source-proposed-${key.replace("/", "-")}`;
            return (
              <li key={key} className="flex flex-wrap items-center justify-between gap-2">
                <span>
                  <span className="font-medium">{p.title}</span> · {p.owner} #{p.number} · rule {p.rule}
                  {missing && (
                    <span id={noteId} className="block text-xs text-text-muted">
                      {missing}
                    </span>
                  )}
                </span>
                <Button
                  type="secondary"
                  htmlType="button"
                  aria-label={`Approve ${p.title} (${key})`}
                  aria-describedby={missing ? noteId : undefined}
                  disabled={!!missing || !!blocked}
                  onClick={() => onApprove(p)}
                >
                  Approve
                </Button>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="text-xs text-text-muted">No open board matches a rule.</p>
      )}
      {capped > 0 && (
        <p className="text-xs text-text-muted">
          {fmtInt(capped)} more matching {capped === 1 ? "board is" : "boards are"} not proposed: the source has no room
          for {capped === 1 ? "it" : "them"} under its board limit.
        </p>
      )}
      {blocked && proposed.length > 0 && <p className="text-xs text-text-muted">{blocked}</p>}
      <p className="text-xs text-text-muted">{BOARD_PROPOSAL_HELP}</p>
    </section>
  );
}
