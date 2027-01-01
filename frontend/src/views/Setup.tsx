import { Fragment, useEffect, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { listTokens, type TokenEntry, importCuratedDoc, type ImportCuratedResult, isAuthDisabled } from "../api";
import { DEFAULT_SETTINGS_TAB, setViewParam, urlParam, useStore, useIdentity } from "../lib/state";
import { toast, toastError } from "../components/Toast";
import { PrivacyFilters, type PrivacyFilterStarter } from "./admin/Blacklist";
import { PageContainer } from "../layout/PageContainer";
import { ScopeBadge } from "../components/ScopeBadge";
import { Alert, PageHeader, TabTrigger, Unavailable } from "../components/ui";
import { Modal } from "../components/ui/Modal";
import { NO_NAMESPACE_PICKED, useNamespaceRoleRead } from "../lib/namespaceRole";
import { callReason } from "../lib/callReason";
import { docsText } from "../lib/docsText";
import { isMemoryNamespace, kindOf } from "../lib/namespace";
import { administersOrg, hasOrgAdminClaim, hasPlatformAdminClaim } from "../lib/role";
import { orgWideAdmin } from "../lib/namespaceUpdate";
import { ConnectAgentButton } from "../components/ConnectAgentButton";
import { FIRST_CALL_POLL_MS, FIRST_CALL_WAIT_MS } from "../lib/clients";
import { useVisiblePoll } from "../lib/hooks";
import { TokensSection } from "./Tokens";
import { ModelsSettings } from "./ModelsSettings";
import { OrgEmbeddingEndpoint } from "./OrgEmbeddingEndpoint";
import { WebhooksSection } from "./WebhooksSection";
import { StructureTab } from "./StructureTab";
import { IdentitySourceTab } from "./IdentitySourceTab";

/** The URL carries the open settings tab
 *  (`?tab=memory`). */
const SETTINGS_TABS = [DEFAULT_SETTINGS_TAB, "memory", "structure", "identity", "models"] as const;
type SettingsTab = (typeof SETTINGS_TABS)[number];
const TAB_LABELS: Record<SettingsTab, string> = {
  tokens: "Tokens",
  memory: "Memory",
  structure: "Structure",
  identity: "Identity",
  models: "Models & keys",
};

function isSettingsTab(v: string | null): v is SettingsTab {
  return SETTINGS_TABS.some((t) => t === v);
}

function readTabParam(): SettingsTab {
  const tab = urlParam("tab");
  return isSettingsTab(tab) ? tab : DEFAULT_SETTINGS_TAB;
}

export function Setup() {
  const identity = useIdentity();
  const namespace = identity.namespace ?? "";
  const openNamespacePicker = useStore((s) => s.openNamespacePicker);
  const setView = useStore((s) => s.setView);
  const whoami = useStore((s) => s.whoami);
  const canManageModels = isAuthDisabled() || hasPlatformAdminClaim(whoami);
  // The org's identity source is an org admin's on a token of that org (org.identity_source
  // is ORG_ADMIN: `authz.org_admin_of`), never an org admin of another org, a platform admin
  // in an org it opened included. The org ops refuse every caller with auth off.
  const canManageIdentity = !!whoami?.authenticated && administersOrg(whoami) && whoami.org === identity.org;
  // The org's embedding endpoint is set and read on an org admin's own token of that org
  // (`authz.org_reach`), never a scoped or delegated one.
  const canRouteEmbedding = orgWideAdmin(whoami, identity.org);
  // list_mine was fetched once at boot (App.tsx) — reuse it, never re-read.
  const mine = useStore((s) => s.myNamespaces);
  // A code index holds no vocabulary: Structure is a memory or tracker namespace's tab, and a
  // tracker's shows its vocabulary alone.
  const tracker = ["tracker", "qa"].includes(kindOf(namespace, mine) ?? "");
  const structureNamespace = isMemoryNamespace(namespace, mine) || tracker ? namespace : "";

  const [tokens, setTokens] = useState<TokenEntry[] | null>(null);
  const loadTokens = () => {
    listTokens()
      .then(setTokens)
      .catch(() => setTokens([]));
  };
  useEffect(loadTokens, []);

  // Structure is a memory namespace's: shown to every role there; one that cannot read it
  // sees what it needs, and nothing is read.
  const structureRead = useNamespaceRoleRead(namespace);
  const structureReason = callReason(
    tracker ? "namespace.list_ontology" : "memory_schema.list",
    structureRead,
    whoami,
    namespace,
  );
  const [tab, setTab] = useState<SettingsTab>(readTabParam);
  // Poll while a token made IN THIS VISIT is waiting for its first call, for at most ten
  // minutes after it was made (so a stale never-used token does not keep every later
  // visit polling forever). Sleeps while the tab is hidden.
  const [mintedAtMs, setMintedAtMs] = useState<number | null>(null);
  const waitingForFirstCall =
    mintedAtMs !== null &&
    Date.now() - mintedAtMs < FIRST_CALL_WAIT_MS &&
    (tokens || []).some((s) => !s.last_used_at && !s.revoked_at);
  // Each poll's reload re-renders, which re-checks the ten-minute window.
  useVisiblePoll(loadTokens, FIRST_CALL_POLL_MS, tab === "tokens" && waitingForFirstCall);

  const onMinted = () => {
    setMintedAtMs(Date.now());
    loadTokens();
  };

  // A link or browser history can change the tab without remounting Settings.
  const navSeq = useStore((s) => s.navSeq);
  useEffect(() => {
    const sync = () => {
      // The Review queue owns `tab` too, and a navigation carries it between the two pages.
      if (urlParam("tab") !== null && !isSettingsTab(urlParam("tab"))) setViewParam("tab", null);
      setTab(readTabParam());
    };
    sync();
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, [navSeq]);
  const selectTab = (t: SettingsTab) => {
    setTab(t);
    setViewParam("tab", t === DEFAULT_SETTINGS_TAB ? null : t);
  };
  // The token form is folded once a live token exists; `null` follows the list.
  const [formOpen, setFormOpen] = useState<boolean | null>(null);

  return (
    <PageContainer>
      <PageHeader
        title="Settings"
        description="Connect agents and manage tokens, memory, and models."
        tab={TAB_LABELS[tab]}
        actions={
          <>
            {tab === "tokens" && <ConnectAgentButton type="primary" onMinted={onMinted} />}
            <Button type="secondary" htmlType="button" onClick={() => setView("connected-accounts")}>
              Connected accounts
            </Button>
          </>
        }
      >
        {tab === "models" ? (
          <>
            {canManageModels && <span className="text-sm text-text-muted">Deployment-wide</span>}
            {canRouteEmbedding && <ScopeBadge kind="org" value={identity.org} />}
          </>
        ) : tab === "identity" ? (
          <ScopeBadge kind="org" value={identity.org} />
        ) : (
          <ScopeBadge kind="namespace" value={namespace} />
        )}
      </PageHeader>
      {!namespace && (
        // No saved pick, no own namespace, no usable claim. Say so here — the landing
        // view — instead of inventing a name. The token reaches no namespace of ANY kind
        // (a code/QA-only token lands on Repositories instead), and the way in is a join
        // or a grant. `code.repos` and `tracker.source.list` are org-level reads at
        // viewer role: a known principal may make them, so the button shows once whoami
        // is known.
        <Alert
          role="status"
          className="mb-6 max-w-2xl"
          state="warning"
          size="medium"
          text={
            <>
              <strong>No namespace selected.</strong> Your token can reach no namespace yet. Join a repository from
              Repositories or a namespace from the namespace picker, or ask for a grant.
              <span className="mt-2 flex flex-wrap items-center gap-3">
                <Button type="empty" htmlType="button" onClick={() => openNamespacePicker(true)}>
                  Namespace picker
                </Button>
                {whoami && (
                  <Button type="primary" htmlType="button" iconLeft="code" onClick={() => setView("code")}>
                    Open repositories
                  </Button>
                )}
              </span>
            </>
          }
        />
      )}
      <Tabs
        value={tab}
        onValueChange={(v) => {
          if (isSettingsTab(v)) selectTab(v);
        }}
      >
        <Tabs.TriggersList aria-label="Settings sections" className="mb-5">
          <TabTrigger value="tokens" icon="key">
            {TAB_LABELS.tokens}
          </TabTrigger>
          {/* Memory's filters, import and webhooks are the picked namespace's. */}
          {!!namespace && (
            <TabTrigger value="memory" icon="light-bulb">
              {TAB_LABELS.memory}
            </TabTrigger>
          )}
          {!!structureNamespace && (
            <TabTrigger value="structure" icon="table">
              {TAB_LABELS.structure}
            </TabTrigger>
          )}
          {canManageIdentity && (
            <TabTrigger value="identity" icon="users">
              {TAB_LABELS.identity}
            </TabTrigger>
          )}
          {(canManageModels || canRouteEmbedding) && (
            <TabTrigger value="models" icon="gear">
              {TAB_LABELS.models}
            </TabTrigger>
          )}
        </Tabs.TriggersList>
        <Tabs.Content value="tokens">
          <TokensSection
            onMinted={onMinted}
            tokens={tokens}
            reloadTokens={loadTokens}
            formOpen={formOpen}
            onFormOpenChange={setFormOpen}
          />
        </Tabs.Content>
        <Tabs.Content value="memory">{namespace ? <MemoryTab /> : <p>{NO_NAMESPACE_PICKED}</p>}</Tabs.Content>
        <Tabs.Content value="structure">
          {/* Keyed by scope: another namespace starts with no rows, draft or dialog of this one. */}
          {!structureNamespace ? (
            <>
              <p>{docsText("ui.structure.not_memory")}</p>
              {hasOrgAdminClaim(whoami) && <p>{docsText("ui.structure.not_memory_org", { org: identity.org })}</p>}
            </>
          ) : structureReason ? (
            <p className="m-0 text-sm text-text-muted">{structureReason}</p>
          ) : (
            <StructureTab key={`${identity.org}/${namespace}`} tracker={tracker} />
          )}
        </Tabs.Content>
        <Tabs.Content value="identity">
          {/* Keyed by org: another org starts with no answer or dialog of this one. */}
          {canManageIdentity ? (
            <IdentitySourceTab key={identity.org} />
          ) : (
            <p>The org identity source is managed by an org admin.</p>
          )}
        </Tabs.Content>
        <Tabs.Content value="models">
          {/* The deployment's models are a platform admin's; the org's own embedding endpoints
              serving them are an org admin's, keyed by org like the Identity tab. */}
          <div className="space-y-8">
            {canManageModels && <ModelsSettings />}
            {canRouteEmbedding && (
              <Fragment key={identity.org}>
                <OrgEmbeddingEndpoint />
                <OrgEmbeddingEndpoint routeRole="content" />
              </Fragment>
            )}
            {!canManageModels && !canRouteEmbedding && <p>Model settings require a platform administrator.</p>}
          </div>
        </Tabs.Content>
      </Tabs>
    </PageContainer>
  );
}

const PRIVACY_STARTERS: PrivacyFilterStarter[] = [
  { pattern: "sk-[A-Za-z0-9]{20,}", pattern_type: "regex", label: "API keys" },
  { pattern: "AKIA[0-9A-Z]{16}", pattern_type: "regex", label: "AWS key IDs" },
  { pattern: "xoxb-[0-9A-Za-z-]{20,}", pattern_type: "regex", label: "Slack bot tokens" },
  { pattern: "\\b\\d{3}-\\d{2}-\\d{4}\\b", pattern_type: "regex", label: "US SSNs" },
];

/** The Memory tab: what is never saved, seeding from a document, and, for a namespace
 *  admin, the namespace's webhooks. */
function MemoryTab() {
  const [importing, setImporting] = useState(false);
  // Shown to every role; below namespace ADMIN it says so and reads no webhook.list.
  const identity = useIdentity();
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(identity.namespace);
  const webhooksReason = callReason("webhook.list", roleRead, whoami, identity.namespace);
  const importReason = callReason("memory.import_curated", roleRead, whoami, identity.namespace);
  // A reason that appears while it is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (importReason) setImporting(false);
  }, [importReason]);
  return (
    <div className="max-w-3xl space-y-8">
      <section aria-labelledby="settings-never-save">
        <h2 id="settings-never-save" className="text-text">
          Never save
        </h2>
        <p className="text-xs text-text-muted mt-0.5 mb-3 max-w-2xl">
          A write whose value matches a pattern is refused — extracted ones too.
        </p>
        <PrivacyFilters key={`${identity.org}/${identity.namespace}`} starters={PRIVACY_STARTERS} />
      </section>

      <section aria-labelledby="settings-seed" className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 max-w-2xl">
          <h2 id="settings-seed" className="text-text">
            Seed from a document
          </h2>
          <p className="text-xs text-text-muted mt-0.5">
            Turn an AGENTS.md, CLAUDE.md or rules file into memories — one per{" "}
            <code className="code-inline text-xs">##</code> section.
          </p>
        </div>
        <Unavailable reason={importReason}>
          <Button type="secondary" htmlType="button" iconLeft="upload" onClick={() => setImporting(true)}>
            Import a document
          </Button>
        </Unavailable>
        <Modal
          open={importing}
          onOpenChange={setImporting}
          title="Import a document"
          description="Paste a Markdown document; each second-level section becomes one memory."
          className="max-w-[720px] w-full"
        >
          <ImportCuratedPanel unavailable={importReason} />
        </Modal>
      </section>

      <WebhooksSection key={`${identity.org}/${identity.namespace}`} unavailable={webhooksReason} />
    </div>
  );
}

const VERDICT_STATES: Record<string, BadgeState> = {
  written: "success",
  merged: "info",
  duplicate: "info",
  rejected_pinned: "danger",
  rejected_checks_required: "danger",
};

/** The sections a required regression suite refused, for the result line: "" when none. */
function suiteRefused(rows: ImportCuratedResult["rows"]): string {
  const keys = rows.filter((r) => r.verdict === "rejected_checks_required").map((r) => r.memory_key);
  return keys.length ? ` · ${keys.length} refused by a required regression suite: ${keys.join(", ")}` : "";
}

/** `unavailable`: why the caller cannot import. The tab closes this dialog when it appears;
 *  the guard in run covers the render before it does. */
function ImportCuratedPanel({ unavailable }: { unavailable: string | null }) {
  const identity = useIdentity();
  const [content, setContent] = useState("");
  const [sourceUri, setSourceUri] = useState("AGENTS.md");
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<ImportCuratedResult | null>(null);

  const run = async () => {
    if (unavailable) return;
    if (!content.trim()) {
      toast("Paste a doc body first", "info");
      return;
    }
    setSubmitting(true);
    setResult(null);
    try {
      const r = await importCuratedDoc(
        { org: identity.org, namespace: identity.namespace },
        { content, source_uri: sourceUri.trim() || "curated_doc" },
      );
      setResult(r);
      const tone = r.rejected > 0 ? "error" : r.written > 0 ? "ok" : "info";
      toast(`Import: ${r.written} written · ${r.merged} merged · ${r.rejected} rejected · ${r.skipped} skipped`, tone);
    } catch (e) {
      toastError("Import failed", e);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="space-y-3">
      <div className="text-xs text-text-muted leading-relaxed">
        Paste a doc that represents reviewed knowledge — your AGENTS.md, CLAUDE.md, .cursor/rules, or any
        operating-principles doc. Each <code className="code-inline text-xs">##</code> section becomes one memory in{" "}
        <code className="code-inline text-xs">{identity.namespace}</code>. The import bypasses the review queue but
        still respects pinned memories: if a section contradicts a pinned memory it's rejected per-row.
      </div>
      <div className="grid grid-cols-[1fr_auto] gap-2">
        <TextField
          aria-label="Source URI for the imported document"
          value={sourceUri}
          onChange={setSourceUri}
          placeholder="source_uri (e.g. AGENTS.md)"
        />
        <Button type="primary" htmlType="button" iconLeft="upload" loading={submitting} onClick={run}>
          Import
        </Button>
      </div>
      <TextAreaField
        aria-label="Markdown to import"
        rows={10}
        value={content}
        onChange={setContent}
        placeholder={`# My Operating Principles\n\n## Backup discipline\n\nI run nightly backups via Borg.\n\n## Coffee preference\n\nBlack, no sugar.`}
      />
      {result && (
        <div className="border-t border-border pt-3">
          <div className="text-xs text-text-muted mb-2">
            Result · {result.rows.length} section{result.rows.length === 1 ? "" : "s"}
            {suiteRefused(result.rows)}
          </div>
          <div className="space-y-1.5">
            {result.rows.map((r, i) => (
              <div key={i} className="flex items-center gap-2 text-xs">
                <Badge text={r.verdict} state={VERDICT_STATES[r.verdict] ?? "neutral"} size="sm" />
                <span className="font-mono text-xs truncate">{r.memory_key}</span>
                <span className="text-text-muted text-xs truncate flex-1">{r.section_heading}</span>
                {r.rejection_reason && (
                  <span className="text-warn text-xs min-w-0 break-words">{r.rejection_reason}</span>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
