/**
 * Instance transfers (`instance.*`, a platform admin's): whole orgs exported from this
 * deployment as a bundle, or a bundle uploaded and imported here. The server's worker runs
 * each; a bundle moves in 4 MiB parts.
 */
import { post } from "../api";
import type { RequestOpts } from "../api";

export type TransferStatus = "receiving" | "queued" | "running" | "ready" | "done" | "failed" | "deleted";

/** One transfer (`server/identity/api/models_instance.py`). */
export interface Transfer {
  id: string;
  kind: "export" | "upload" | "import";
  status: TransferStatus;
  requested_by: string;
  orgs: string[];
  namespaces: string[];
  bundle_id: string;
  map_yaml: string;
  apply: boolean;
  expect_plan: string;
  parts: number;
  size: number;
  sha256: string;
  /** An export's or upload's manifest summary; an import's `plan` lines, `digest` and `receipt`. */
  result: { plan?: string[]; digest?: string; receipt?: unknown; [k: string]: unknown };
  error: string;
  attempts: number;
  created_at: string;
  updated_at: string;
  expires_at: string;
}

/** The statuses of a transfer that has not ended. */
export const OPEN_TRANSFER: ReadonlySet<TransferStatus> = new Set(["receiving", "queued", "running"]);

/** The server takes a part of at most 4 MiB. */
export const PART_BYTES = 4 * 1024 * 1024;

export async function listTransfers(opts: RequestOpts = {}): Promise<Transfer[]> {
  const out = await post<{ transfers: Transfer[] }>("/v1/instance.transfer.list", { limit: 100 }, opts.signal);
  return out.transfers;
}

export function getTransfer(id: string, signal?: AbortSignal): Promise<Transfer> {
  return post<Transfer>("/v1/instance.transfer.get", { transfer_id: id }, signal);
}

export function exportOrgs(orgs: string[], namespaces: string[]): Promise<Transfer> {
  return post<Transfer>("/v1/instance.export", { orgs, namespaces: namespaces.length ? namespaces : null });
}

/** Plan an import of a stored bundle, or with `expectPlan` write the plan reviewed. */
export function importBundle(bundleId: string, mapYaml: string, expectPlan = ""): Promise<Transfer> {
  return post<Transfer>("/v1/instance.import", {
    bundle_id: bundleId,
    map_yaml: mapYaml,
    apply: expectPlan !== "",
    expect_plan: expectPlan,
  });
}

export function deleteTransfer(id: string): Promise<Transfer> {
  return post<Transfer>("/v1/instance.transfer.delete", { transfer_id: id });
}

function toBase64(bytes: Uint8Array): string {
  let s = "";
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

function fromBase64(b64: string): Uint8Array {
  const s = atob(b64);
  const out = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
  return out;
}

/** Send a bundle's tar in parts; the upload, queued for the server's check (a bundle checks
 *  its files against its manifest, so the tar's own hash is left to the server). */
export async function uploadBundle(
  file: Blob,
  onPart?: (sent: number) => void,
  partBytes = PART_BYTES,
): Promise<Transfer> {
  if (file.size === 0) throw new Error("The file is empty");
  let transfer: Transfer | undefined;
  for (let seq = 0, at = 0; at < file.size; seq++, at += partBytes) {
    const bytes = new Uint8Array(await file.slice(at, at + partBytes).arrayBuffer());
    const sent: Transfer = await post<Transfer>("/v1/instance.bundle.put_part", {
      transfer_id: transfer ? transfer.id : "",
      seq,
      data_b64: toBase64(bytes),
      last: at + partBytes >= file.size,
    });
    transfer = sent;
    onPart?.(Math.min(at + partBytes, file.size));
  }
  return transfer as Transfer;
}

/** A stored bundle's tar, joined from its parts. */
export async function downloadBundle(t: Transfer, onPart?: (got: number) => void): Promise<Blob> {
  const parts: BlobPart[] = [];
  for (let seq = 0; seq < t.parts; seq++) {
    const part = await post<{ data_b64: string }>("/v1/instance.bundle.get_part", { transfer_id: t.id, seq });
    parts.push(fromBase64(part.data_b64) as BlobPart);
    onPart?.(seq + 1);
  }
  return new Blob(parts, { type: "application/x-tar" });
}
