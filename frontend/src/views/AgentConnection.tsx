import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { createToken, type TokenCreated, type MyNamespaceEntry } from "../api";
import { useIdentity, useStore } from "../lib/state";
import { useAbortableEffect } from "../lib/hooks";
import { sharedMine } from "../lib/sharedReads";
import { rowRole } from "../lib/role";
import {
  agentConnection,
  checkConnection,
  connectionClaims,
  matchesScope,
  memoryChoices,
  type AgentScope,
} from "../lib/agentConnection";
import {
  CLIENTS,
  claudeMcpAddCommand,
  codexToolTables,
  configPreviewText,
  formatMcpConfig,
  isClientId,
  type ClientId,
} from "../lib/clients";
import { Alert, Loading } from "../components/ui";
import { Summary } from "../components/ui/Summary";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import { Modal } from "../components/ui/Modal";
import { CopyButton } from "../components/CopyButton";
import { toastError } from "../components/Toast";

type SetupProps = {
  repository?: string;
  personal: boolean;
  onAdvanced: () => void;
  onMinting?: (v: boolean) => void;
  onClose: () => void;
  onMinted: (r: TokenCreated) => void;
  focusTitle: boolean;
  repoNames: Record<string, { repo: string; branch: string }>;
};

export function AgentConnection(props: SetupProps) {
  const { org, namespace } = useIdentity();
  const who = useStore((s) => s.whoami);
  const [rows, setRows] = useState<MyNamespaceEntry[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const [client, setClient] = useState<ClientId>("claude-code");
  const [choice, setChoice] = useState<string>();
  const [repo, setRepo] = useState<string>();
  const [save, setSave] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const [issued, setIssued] = useState<{ token: TokenCreated; scope: AgentScope }>();
  const title = useRef<HTMLHeadingElement>(null);
  const pending = useRef<AbortController>();
  useEffect(() => {
    if (props.focusTitle) title.current?.focus();
    return () => pending.current?.abort();
  }, [props.focusTitle]);
  useAbortableEffect(
    async (_, live) => {
      try {
        const all = await sharedMine(org);
        if (live()) setRows(all);
      } catch {
        if (live()) setFailed(true);
      }
    },
    [org, retry],
  );
  const active = rows ?? [];
  const spaces = memoryChoices(active);
  const repos = active.filter((r) => r.kind === "code" && r.status === "active" && r.role !== "jwt" && !r.inherited);
  const memory =
    choice ??
    spaces.find((r) => r.namespace === namespace)?.namespace ??
    (spaces.length === 1 ? spaces[0].namespace : "");
  const selected = spaces.find((r) => r.namespace === memory);
  const effective = selected && who ? rowRole(who, selected, active) : null;
  const canSave = selected && selected.role !== "viewer" && (effective === "writer" || effective === "admin");
  const repository = repo ?? repos.find((r) => r.namespace === (props.repository ?? namespace))?.namespace ?? "";
  const missingRepo = !!props.repository && repo === undefined && !repository;
  const scope = { client, memory, repository, save: !!canSave && save };
  const connect = async () => {
    if (!selected || busy || pending.current || missingRepo) return;
    const attempt = new AbortController();
    pending.current = attempt;
    setBusy(true);
    setProblem("");
    const timer = window.setTimeout(() => attempt.abort(), 12000);
    try {
      await checkConnection(scope, attempt.signal);
      if (attempt.signal.aborted) return;
      window.clearTimeout(timer);
      props.onMinting?.(true);
      const token = await createToken({
        namespaces: connectionClaims(scope),
        ...(scope.repository ? { include_bound_trackers: false } : {}),
        ttl_days: 90,
        ...(scope.save ? { saves_to: memory } : {}),
        ...(props.personal ? { personal: true, live_accounts: false } : {}),
      });
      setIssued({ token, scope });
      props.onMinted(token);
    } catch (e) {
      if (attempt.signal.aborted) setProblem("The server check timed out. Try again.");
      else toastError("Could not connect", e);
    } finally {
      window.clearTimeout(timer);
      pending.current = undefined;
      props.onMinting?.(false);
      setBusy(false);
    }
  };
  return (
    <section className="rounded-2xl border border-border bg-surface p-4 space-y-4" aria-labelledby="agent-setup-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 ref={title} tabIndex={-1} id="agent-setup-title">
          Agent access
        </h4>
        <Button type="empty" htmlType="button" disabled={busy} onClick={props.onClose}>
          Cancel
        </Button>
      </div>
      {failed ? (
        <div className="space-y-2">
          <Alert role="alert" state="danger" text="Could not read your team spaces." />
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => {
              setFailed(false);
              setRetry((r) => r + 1);
            }}
          >
            Retry
          </Button>
        </div>
      ) : !rows ? (
        <Loading layout="inline" label="Loading your team spaces" />
      ) : !spaces.length ? (
        <Alert state="info" text="Join a memory namespace or create one in Advanced to share findings." />
      ) : (
        <>
          <Select
            label="Agent"
            value={client}
            disabled={busy}
            onSelect={(v) => {
              if (isClientId(v)) setClient(v);
            }}
          >
            {CLIENTS.map((c) => (
              <Select.Item key={c.id} value={c.id}>
                {c.label}
              </Select.Item>
            ))}
          </Select>
          <Select
            label="Team memory"
            placeholder="Choose a namespace"
            value={memory}
            disabled={busy}
            onSelect={(v) => {
              setChoice(v);
              setSave(false);
            }}
          >
            {spaces.map((s) => (
              <Select.Item key={s.namespace} value={s.namespace}>
                {s.namespace}
              </Select.Item>
            ))}
          </Select>
          {missingRepo && (
            <div className="space-y-2">
              <Alert
                state="warning"
                text="This repository needs a direct grant. Choose another repository or continue with memory only."
              />
              <Button type="secondary" htmlType="button" onClick={() => setRepo("")}>
                Use memory only
              </Button>
            </div>
          )}
          {repos.length > 0 && (
            <Select
              label="Repository"
              value={repository || "-"}
              disabled={busy}
              onSelect={(v) => setRepo(v === "-" ? "" : v)}
            >
              <Select.Item value="-">None · memory only</Select.Item>
              {repos.map((r) => {
                const details = props.repoNames[r.namespace];
                return (
                  <Select.Item key={r.namespace} value={r.namespace}>
                    {details ? details.repo + " · " + details.branch + " (" + r.namespace + ")" : r.namespace}
                  </Select.Item>
                );
              })}
            </Select>
          )}
          {selected && (
            <>
              {canSave ? (
                <ChoiceGroup<"read" | "save">
                  label="Team memory access"
                  disabled={busy}
                  inline
                  value={scope.save ? "save" : "read"}
                  onChange={(v) => setSave(v === "save")}
                  options={[
                    { value: "read", label: "Read only" },
                    { value: "save", label: "Read and save" },
                  ]}
                />
              ) : (
                <p className="text-sm text-text-muted">Your access allows reading only.</p>
              )}
              <Receipt scope={scope} />
            </>
          )}
          <p className="text-xs text-text-muted">
            The token lasts up to 90 days and{" "}
            {props.personal ? "acts as you without live account search" : "acts as a separate agent"}. Revoke it in
            Settings › Tokens.
          </p>
        </>
      )}
      {problem && <Alert role="alert" state="warning" text={problem} />}
      <div className="flex flex-wrap items-center gap-3">
        {selected && (
          <Button type="primary" htmlType="button" disabled={busy || missingRepo} onClick={connect}>
            {busy ? "Checking access…" : "Check tools and create token"}
          </Button>
        )}
        <Button type="secondary" htmlType="button" disabled={busy} onClick={props.onAdvanced}>
          Advanced setup
        </Button>
      </div>
      <p className="text-xs text-text-muted">
        Use Advanced for recording plugins, multiple spaces, custom expiry or a script.
      </p>
      {issued && <SetupResult {...issued} org={org} onClose={props.onClose} />}
    </section>
  );
}

function Receipt({ scope }: { scope: AgentScope }) {
  return (
    <div className="space-y-1 rounded-lg bg-surface-2 p-3 text-sm break-words" role="status">
      <div>
        {CLIENTS.find((c) => c.id === scope.client)?.label} can{" "}
        {scope.save ? "read and save findings in" : "only read findings in"} <strong>{scope.memory}</strong>.
      </div>
      <div>{scope.repository ? "Read code in " + scope.repository + "." : "No repository access requested."}</div>
      <div className="text-xs text-text-muted">
        This setup adds no recording hooks. Existing plugins keep their settings.
      </div>
    </div>
  );
}

function Snippet({ text, label }: { text: string; label: string }) {
  return (
    <div className="relative">
      <pre className="text-xs font-mono rounded-lg bg-surface-2 p-3 pr-20 overflow-auto whitespace-pre-wrap break-all">
        {text}
      </pre>
      <CopyButton text={text} label="Copy" ariaLabel={label} />
    </div>
  );
}

function SetupResult({
  scope,
  token,
  org,
  onClose,
}: {
  scope: AgentScope;
  token: TokenCreated;
  org: string;
  onClose: () => void;
}) {
  const plan = agentConnection(scope);
  const valid = matchesScope(scope, token, org);
  const config = formatMcpConfig({
    client: scope.client,
    token: token.token,
    mcpUrl: window.location.origin + plan.path,
    tokenEnv: "LOOM_TEAM_MCP_TOKEN",
    tools: plan.tools,
  });
  // Keep the bearer out of shell history and out of any plugin's LOOM_API_KEY.
  const command =
    scope.client === "claude-code"
      ? claudeMcpAddCommand({ mcpUrl: window.location.origin + plan.path, token: "$LOOM_CLAUDE_SETUP_TOKEN" })
      : config.command;
  const setup = !command
    ? configPreviewText(config)
    : scope.client === "codex"
      ? "read -rs LOOM_TEAM_MCP_TOKEN && export LOOM_TEAM_MCP_TOKEN && " + command
      : "(read -rs LOOM_CLAUDE_SETUP_TOKEN && " + command + ")";
  const limits = scope.client === "codex" ? codexToolTables("loom", plan.tools).trim() : "";
  return (
    <Modal
      open
      title="Connect your agent"
      className="max-w-[680px] w-full"
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
    >
      {!valid ? (
        <Alert
          role="alert"
          state="warning"
          text={
            "The server returned different access. Revoke " +
            token.name +
            " in Settings › Tokens and check your server."
          }
        />
      ) : (
        <div className="space-y-3 text-sm">
          <Receipt scope={scope} />
          <p>Server tools and token scope checked. Client connection pending.</p>
          {token.mcp_url.split("?")[0] !== window.location.origin + "/mcp" && (
            <p>This setup uses the dashboard address checked here. Make sure the client can reach it.</p>
          )}
          {token.saves_to == null && (
            <p>
              The server could not confirm the default space. Name <strong>{scope.memory}</strong> on memory calls.
            </p>
          )}
          <Alert
            state="warning"
            size="small"
            text="This setup contains your token. Copy it now and keep it private. Replace any existing Loom entry instead of adding a second one."
          />
          <div className="font-medium">
            1. {config.command ? "Run in Bash or Zsh" : "Merge into the client’s MCP configuration"}
          </div>
          <Snippet text={setup} label="Copy agent setup" />
          {command && (
            <>
              <p>When the command waits for input, paste this token and press Enter. The input stays hidden.</p>
              <Snippet text={token.token} label="Copy agent token" />
            </>
          )}
          {limits && (
            <>
              <p>
                For long code reads, add this table to <code>~/.codex/config.toml</code> if missing.
              </p>
              <Snippet text={limits} label="Copy code output limit" />
            </>
          )}
          {scope.client === "codex" && (
            <p>Start Codex from that shell. Keep LOOM_TEAM_MCP_TOKEN available for future sessions.</p>
          )}
          <details>
            <Summary>Connection details</Summary>
            <p className="break-all">
              {token.name} · {plan.tools.join(", ")}
            </p>
            {scope.client === "codex" && <Snippet text={configPreviewText(config)} label="Copy manual configuration" />}
          </details>
          <div className="font-medium">2. Check the client in a fresh session</div>
          <p>
            Check the client’s Loom tool list against Connection details. Check for duplicate entries and recording
            plugins
            {["claude-code", "codex"].includes(scope.client) ? (
              <>
                {" "}
                with <code>loom doctor --client --server-url {window.location.origin}</code>
              </>
            ) : null}
            .
          </p>
          <div className="font-medium">3. Verify a handoff</div>
          {scope.save ? (
            <>
              <p>
                For an approved sample from outside Loom, replace the key and text below. This writes one shared note.
                Keep the returned memory ID.
              </p>
              <Snippet
                label="Copy sample write"
                text={
                  "Call loom_memory_set once with " +
                  JSON.stringify({
                    namespace: scope.memory,
                    agent: "handoff",
                    user_id: "-",
                    session_id: "-",
                    memory_key: "<unique-key>",
                    value: "<approved sample>",
                    labels: [],
                    if_match_sha256: "absent",
                  })
                }
              />
              <p>Open a second client with a separate reader token for the same team.</p>
            </>
          ) : (
            <p>Ask the writer for the key, agent name and memory ID of an approved shared finding.</p>
          )}
          <p>In a fresh session, replace the placeholders. Compare the ID and text to the original.</p>
          <Snippet
            label="Copy handoff check"
            text={
              "Call loom_memory_get once with " +
              JSON.stringify({
                namespace: scope.memory,
                agent: scope.save ? "handoff" : "<agent>",
                user_id: "-",
                session_id: "-",
                memory_key: "<unique-key>",
              }) +
              ". Show the memory ID, source, saved time and text or report a miss or error. Do not search or save."
            }
          />
          <Button type="primary" htmlType="button" onClick={onClose}>
            Done
          </Button>
        </div>
      )}
    </Modal>
  );
}
