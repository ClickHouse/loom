// The audit rows of one document, for Check a document. Not re-exported by src/api.ts: only
// that panel reads it, so it loads with the Audit log page rather than with the shell.
import { post } from "../api";
import type { AuditEntry, Identity, RequestOpts } from "../api";

/** One page of the rows about one document (`document`: its address, or a Drive or Slack
 *  link to it), or about a source's documents whose item time falls on one UTC day
 *  (`document_source` with `document_day`, YYYY-MM-DD), newest first; namespace admins.
 *  `document_hmacs`: the keyed address hashes the rows were matched on, and
 *  `document_sha256s` the sha256s, which rows an earlier server wrote hold;
 *  `document_sha256_of` the sha256 of the address each keyed hash names;
 *  `documents_withheld` true when deletion rows that name the namespace's documents were
 *  left out for the caller, whose labels may hide a document they name. A server a release behind
 *  names the fields in `ignored_args` and answers every row. */
export async function listDocumentAudit(
  id: Pick<Identity, "org" | "namespace">,
  opts: {
    document?: string;
    document_source?: string;
    document_day?: string;
    cursor?: string;
    limit?: number;
  } & RequestOpts,
): Promise<{
  rows: AuditEntry[];
  next_cursor?: string | null;
  document_hmacs?: string[] | null;
  document_sha256s?: string[] | null;
  document_sha256_of?: Record<string, string> | null;
  documents_withheld?: boolean | null;
  ignored_args?: string[];
}> {
  const { signal, ...fields } = opts;
  return post("/v1/audit.list", { org: id.org, namespace: id.namespace, limit: 100, ...fields }, signal);
}
