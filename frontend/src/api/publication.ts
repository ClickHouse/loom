// Publication requests: a person whose memory was kept asks the people who could publish it to
// a target to do so (`memory.publish_request`), and one of them declines (`memory.publish_decline`).
// The memory drawer's client and Labelled outputs' Requests list's.
import { post } from "../api";
import { ApiError } from "../lib/errors";

export type RequestState = "open" | "declined" | "published" | "withdrawn" | "gone";

/** A memory's request as its person reads it. */
export interface PublicationRequest {
  request_id: string;
  state: RequestState;
  target: string;
  opened_at: string;
  closed_at: string | null;
  holders: string[];
}

/** The answer of a request or its dry run: who could publish the memory to the target, and
 *  the memory's open or last request; `found` false for a memory not kept for the caller. */
export interface PublishRequestAnswer {
  found: boolean;
  requested: boolean;
  holders: string[];
  request: PublicationRequest | null;
}

/** The 409 of a target no one can publish the memory to. */
export const noPublisher = (e: unknown): boolean =>
  e instanceof ApiError && e.code === "PRECONDITION_FAILED" && e.detail.reason === "no_publisher";

/** Ask for the memory's publication to `target`, or with `dryRun` only read who could and the
 *  memory's request; a dry run may leave `target` out to read its last request to any target. */
export async function publicationRequest(
  org: string,
  memoryId: string,
  target: string | null,
  dryRun: boolean,
  signal?: AbortSignal,
): Promise<PublishRequestAnswer> {
  const r = await post<Partial<PublishRequestAnswer>>(
    "/v1/memory.publish_request",
    { org, memory_id: memoryId, ...(target ? { target } : {}), dry_run: dryRun },
    signal,
  );
  return {
    found: r.found !== false,
    requested: r.requested === true,
    holders: r.holders ?? [],
    request: r.request ?? null,
  };
}

/** Decline a request naming the caller. False when it is no longer open or names someone else. */
export async function declinePublication(org: string, requestId: string): Promise<boolean> {
  const r = await post<{ declined?: boolean }>("/v1/memory.publish_decline", { org, request_id: requestId });
  return r.declined === true;
}
