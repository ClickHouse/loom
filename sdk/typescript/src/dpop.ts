/**
 * DPoP proofs (RFC 9449) for a bot whose token is bound to a key it holds. Mirrors the
 * Python SDK's `loom.dpop`: an ephemeral P-256 key made with Web Crypto, which cannot be
 * exported and is new for each process, and one proof per request. A server that binds
 * tokens answers the bot's token request with `token_type: DPoP`; every request then
 * carries `Authorization: DPoP <token>` and a fresh proof (`MachineLogin`).
 */

const SIGNING = { name: "ECDSA", hash: "SHA-256" } as const;

/** `url` as a proof names it (`htu`): without its query and fragment. */
export function proofUrl(url: string): string {
  const u = new URL(url);
  return `${u.origin}${u.pathname}`;
}

/** The hash a proof sent with `accessToken` carries: SHA-256, base64url. */
export async function athOf(accessToken: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(accessToken));
  return Buffer.from(digest).toString("base64url");
}

function b64url(text: string): string {
  return Buffer.from(text).toString("base64url");
}

/** An ephemeral P-256 key that signs DPoP proofs. */
export class ProofKey {
  readonly #key: CryptoKey;
  readonly #jwk: JsonWebKey;

  private constructor(key: CryptoKey, jwk: JsonWebKey) {
    this.#key = key;
    this.#jwk = jwk;
  }

  static async generate(): Promise<ProofKey> {
    const pair = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, false, ["sign"]);
    const { kty, crv, x, y } = await crypto.subtle.exportKey("jwk", pair.publicKey);
    return new ProofKey(pair.privateKey, { kty, crv, x, y });
  }

  /** A proof for one `method` request to `url` at `nowMs`, carrying `accessToken`'s hash when the request sends one. */
  async proof(method: string, url: string, accessToken: string | undefined, nowMs: number): Promise<string> {
    const claims: Record<string, unknown> = {
      jti: crypto.randomUUID().replace(/-/g, ""),
      htm: method.toUpperCase(),
      htu: proofUrl(url),
      iat: Math.floor(nowMs / 1000),
    };
    if (accessToken !== undefined) claims.ath = await athOf(accessToken);
    const header = { typ: "dpop+jwt", alg: "ES256", jwk: this.#jwk };
    const input = `${b64url(JSON.stringify(header))}.${b64url(JSON.stringify(claims))}`;
    // Web Crypto signs ECDSA as r || s, the form ES256 takes.
    const sig = await crypto.subtle.sign(SIGNING, this.#key, new TextEncoder().encode(input));
    return `${input}.${Buffer.from(sig).toString("base64url")}`;
  }
}
