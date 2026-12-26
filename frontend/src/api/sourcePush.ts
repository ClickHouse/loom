import { post } from "../api";
import { requireApplied } from "../lib/notApplied";

type Source = { org: string; namespace: string; name: string };

/** How a setup's deliveries are signed: the provider's own scheme, or Standard Webhooks. */
export type PushScheme = "provider" | "standard_webhooks";

/** The kinds the provider's own scheme serves, as the server's `PROVIDER_KINDS`. */
export const PROVIDER_KINDS = ["gdrive", "notion", "linear"];
/** The kinds a Standard Webhooks setup serves, as the server's `HINT_KINDS`. */
export const HINT_KINDS = ["slack", "recording", "github", "linear"];

/** The signing schemes a source of `kind` can take, the provider's first. */
export function schemesFor(kind: string): PushScheme[] {
  return [
    ...(PROVIDER_KINDS.includes(kind) ? (["provider"] as const) : []),
    ...(HINT_KINDS.includes(kind) ? (["standard_webhooks"] as const) : []),
  ];
}

export type PushStatus = {
  enabled: boolean;
  status: string;
  provider: string;
  /** How the setup's deliveries are signed; absent from an older server, which knows the provider's scheme only. */
  scheme?: string;
  generation: string;
  callback_url: string;
  challenge_fingerprint: string;
  verification_token: string;
  channels: number;
  expires_at: number;
  /** When a verified notification last recorded a sync request, ISO UTC; "" for none, absent from an older server. */
  last_delivery_at?: string;
  /** The share of written documents the notifications' syncs wrote, 0 to 1; null before one wrote any. */
  hint_share?: number | null;
  /** The request fields the server did not read: an older server names `scheme`. */
  ignored_args?: string[];
};

export function sourcePushStatus(source: Source, reveal = false, signal?: AbortSignal): Promise<PushStatus> {
  return post("/v1/knowledge.source.push_status", { ...source, reveal_challenge: reveal }, signal);
}

/** Sends `scheme` only for Standard Webhooks: the provider's scheme is the server's default.
 *  A server a release behind sets up the provider's scheme in its place and names `scheme`
 *  as ignored, which throws a NotAppliedError: a new setup after the upgrade replaces it. */
export async function configureSourcePush(
  source: Source,
  enabled: boolean,
  scheme: PushScheme = "provider",
): Promise<PushStatus> {
  const signed = scheme === "standard_webhooks" ? { scheme } : {};
  const answer = await post<PushStatus>("/v1/knowledge.source.push_configure", { ...source, enabled, ...signed });
  return requireApplied("knowledge.source.push_configure", answer, Object.keys(signed), { labels: SCHEME_LABEL });
}

const SCHEME_LABEL = { scheme: "Standard Webhooks signing" };

export function confirmSourcePush(source: Source, status: PushStatus, secret = ""): Promise<PushStatus> {
  return post("/v1/knowledge.source.push_confirm", {
    ...source,
    generation: status.generation,
    challenge_fingerprint: status.challenge_fingerprint,
    signing_secret: secret,
  });
}
