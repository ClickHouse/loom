import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { memoryKeyError } from "./memoryKeyError";
import { useSharedWriteRule } from "./useSharedWriteRule";
import { moveToTeam, type KeyTakenDetail } from "../api";
import { toast } from "../components/Toast";
import { Alert, fieldError } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { refusalLine, toastCommitted } from "../lib/errorWords";
import { ApiError, isPublicationPending } from "../lib/errors";
import { formatValue } from "../lib/format";

interface Props {
  org: string;
  /** The team's namespace the note is about. */
  team: string;
  memoryKey: string;
  onClose: () => void;
  /** The team holds the note, under `key`. */
  onMoved: (key: string) => void;
  /** Opens the memory the team holds under a key. */
  onOpenTeam: (key: string) => void;
}

/** Moves a private note to the team it is about. When another memory of the team holds the key,
 *  the dialog shows both texts and offers another key or the team's memory. */
export function MoveToTeamDialog({ org, team, memoryKey, onClose, onMoved, onOpenTeam }: Props) {
  const [newKey, setNewKey] = useState("");
  const [taken, setTaken] = useState<KeyTakenDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const rule = useSharedWriteRule(org, team);
  const key = newKey.trim();
  const keyError = memoryKeyError(key);

  const sameText = !!taken && formatValue(taken.private.value) === formatValue(taken.team.value);

  const onSubmit = async () => {
    if (busy || rule === "checking" || rule === "review" || (taken && (!key || keyError))) return;
    setBusy(true);
    setError(null);
    try {
      const moved = await moveToTeam(org, team, memoryKey, key || undefined);
      toast(`Moved to ${team}.`, "ok");
      onMoved(moved.memory_key);
    } catch (e) {
      if (isPublicationPending(e)) {
        toastCommitted(e, `Moved to ${team}. Lists may show the old state for a moment.`);
        onMoved(key || memoryKey);
        return;
      }
      setBusy(false);
      if (e instanceof ApiError && e.code === "KEY_TAKEN") setTaken(e.detail as unknown as KeyTakenDetail);
      else setError(refusalLine(e));
    }
  };

  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title={`Move to ${team}`} className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void onSubmit();
        }}
      >
        <div className="space-y-4">
          {rule === "review" ? (
            <Alert
              state="info"
              text={`${team} requires admin review. Your note stays private. To share selected text, open Add memory in ${team} and submit a proposal.`}
            />
          ) : (
            <p className="text-sm text-text-muted">
              Everyone who can read {team} will see this note, with your name and its date. It stops being private.
            </p>
          )}
          {taken && (
            <>
              <Alert
                role="alert"
                state="warning"
                text={
                  <>
                    <strong>Not moved.</strong> {team} already has another memory under{" "}
                    <code className="font-mono">{taken.team.key}</code>.
                    {sameText &&
                      " Its text is the same, but it applies to another repository, session, branch or person, or no search returns it."}
                  </>
                }
              />
              <Text label="Your note" value={formatValue(taken.private.value)} />
              <Text
                label="The team's memory"
                value={taken.team.value === null ? "Its text is not shown here." : formatValue(taken.team.value)}
              />
              <TextField
                id="move-new-key"
                label="New key for your note"
                value={newKey}
                onChange={setNewKey}
                placeholder={`${memoryKey}_2`}
                {...fieldError("move-new-key-error", keyError)}
              />
            </>
          )}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose}>
            Cancel
          </Button>
          {taken?.team.memory_id && (
            <Button type="secondary" htmlType="button" onClick={() => onOpenTeam(taken.team.key)}>
              Open the team's memory
            </Button>
          )}
          <Button
            type="primary"
            htmlType="submit"
            disabled={busy || rule === "checking" || rule === "review" || (!!taken && (!key || !!keyError))}
            loading={busy}
          >
            {taken ? "Rename" : "Move"}
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function Text({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <h3 className="m-0 text-xs font-medium text-text-muted">{label}</h3>
      <p className="m-0 mt-1 max-h-40 overflow-y-auto text-sm break-words whitespace-pre-wrap">{value}</p>
    </div>
  );
}
