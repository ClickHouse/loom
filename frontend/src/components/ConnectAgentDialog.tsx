import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { ChoiceGroup } from "./ui/ChoiceGroup";
import { Summary } from "./ui/Summary";
import { agentConnection, checkConnection } from "../lib/agentConnection";
import { isAuthDisabled } from "../api";
import { claudePluginEndpoint, pluginInstallLines } from "../lib/clients";
import { docsUrl } from "../lib/docsLinks";
import { Modal } from "./ui/Modal";
import { Alert, ExternalLink, Loading } from "./ui";
import { CopyButton } from "./CopyButton";

/** The token form, with the dialog that shows each client's setup once a token is made:
 *  the Tokens page's own, loaded only when the dialog opens. */
const QuickConnect = lazy(() => import("../views/Tokens").then((m) => ({ default: m.QuickConnect })));

const INSTRUCTIONS_ID = "connect-agent-instructions";

/**
 * ConnectAgentDialog — connecting an agent from wherever the page is: an empty list an
 * agent fills opens it in place, with no move to Settings. With auth on it is the
 * token form (the Tokens page's `QuickConnect`); with auth off, the plugin install lines,
 * since that server takes no token. Opening focuses the instructions, so a reader starts
 * on what the dialog is for; closing returns focus to the opener (`ui/Modal`). Pages open it
 * through `ConnectAgentButton`, which loads this module on the first press.
 */
export function ConnectAgentDialog({
  open,
  onOpenChange,
  repository,
  onMinted,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  repository?: string;
  onMinted?: () => void;
}) {
  const authOff = isAuthDisabled();
  const [minting, setMinting] = useState(false);
  return (
    <Modal
      open={open}
      closeDisabled={minting}
      onOpenChange={onOpenChange}
      title="Connect an agent"
      className="w-full max-w-[720px]"
      onOpenAutoFocus={(e) => {
        e.preventDefault();
        document.getElementById(INSTRUCTIONS_ID)?.focus();
      }}
    >
      {authOff ? (
        <AuthOffConnect instructionsId={INSTRUCTIONS_ID} />
      ) : (
        <>
          <p id={INSTRUCTIONS_ID} tabIndex={-1} className="text-sm text-text-muted">
            Choose what your agent can read and whether it can save findings. Check the connection in a fresh session.
          </p>
          <div className="mt-1 mb-3">
            <ExternalLink href={docsUrl("features/integrations/mcp-clients.md")} size="sm">
              Learn more: connecting an agent
            </ExternalLink>
          </div>
          <Suspense fallback={<Loading layout="inline" label="Loading the token form" />}>
            {/* Cancel, or the token's setup dialog closing, is done with: the dialog closes. */}
            <QuickConnect
              focusTitle={false}
              onMinting={setMinting}
              repository={repository}
              onMinted={onMinted ?? (() => {})}
              onClose={() => onOpenChange(false)}
            />
          </Suspense>
        </>
      )}
    </Modal>
  );
}

/** With sign-in off, a tool list cannot grant or restrict access to the server. */
export function AuthOffConnect({ instructionsId }: { instructionsId?: string }) {
  const endpoint = claudePluginEndpoint(`${window.location.origin}/mcp`);
  const lines = `${pluginInstallLines("claude-code")} --config "server_url=${endpoint}"`;
  const [client, setClient] = useState<"claude-code" | "codex" | "other">("claude-code");
  const [mode, setMode] = useState<"read" | "save">("read");
  const [state, setState] = useState<"idle" | "busy" | "checked" | "failed">("idle");
  const scope = { repository: "", save: mode === "save" };
  const url = window.location.origin + agentConnection(scope).path;
  const command =
    client === "other"
      ? url
      : client === "codex"
        ? `codex mcp add loom --url "${url}"`
        : `claude mcp add --transport http loom "${url}" -s user`;
  const check = async () => {
    setState("busy");
    try {
      await checkConnection(scope, AbortSignal.timeout(12000));
      setState("checked");
    } catch {
      setState("failed");
    }
  };
  return (
    <div className="mt-2 space-y-3">
      <p id={instructionsId} tabIndex={instructionsId ? -1 : undefined} className="text-sm text-text-muted">
        This server runs for one person, so no token is needed. Anyone who can reach it has full access. These choices
        limit the tools on this connection only.
      </p>
      <ChoiceGroup<"claude-code" | "codex" | "other">
        inline
        label="Agent"
        value={client}
        onChange={setClient}
        options={[
          { value: "claude-code", label: "Claude Code" },
          { value: "codex", label: "Codex" },
          { value: "other", label: "Other MCP client" },
        ]}
      />
      <ChoiceGroup<"read" | "save">
        inline
        disabled={state === "busy"}
        label="Memory tools"
        value={mode}
        onChange={(v) => {
          setMode(v);
          setState("idle");
        }}
        options={[
          { value: "read", label: "Read only" },
          { value: "save", label: "Read and save" },
        ]}
      />
      {state === "checked" ? (
        <>
          <p className="text-sm">
            Use this {client === "other" ? "URL" : "command"} once, then start a fresh session. This entry adds no
            recording hooks.
          </p>
          <CopyBlock text={command} label="Copy setup" />
        </>
      ) : (
        <Button type="primary" htmlType="button" disabled={state === "busy"} onClick={check}>
          Check tools and show setup
        </Button>
      )}
      {state === "failed" && (
        <Alert
          state="warning"
          role="alert"
          text="Could not verify the requested tools. Check the server version and try again."
        />
      )}
      <details>
        <Summary>Advanced setup for coding and recording</Summary>
        <p className="text-sm">
          The Claude Code plugin provides code and memory tools and runs hooks. Use one setup per client. For other
          clients see Settings › Tokens.
        </p>
        <CopyBlock text={lines} label="Copy commands" />
      </details>
    </div>
  );
}

function CopyBlock({ text, label }: { text: string; label: string }) {
  return (
    <div className="relative">
      <pre className="text-xs font-mono bg-surface-2 border border-border rounded-sm p-2.5 pr-32 max-h-40 overflow-auto whitespace-pre-wrap break-all">
        {text}
      </pre>
      <CopyButton text={text} label={label} className="absolute top-1.5 right-1.5" />
    </div>
  );
}
