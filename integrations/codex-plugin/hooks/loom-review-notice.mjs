// A synchronous SessionStart hook for a human-visible notice. The ordinary
// SessionStart hook prints agent context; this hook uses Claude Code's
// user-visible systemMessage field instead.

import {
  postBounded,
  planeEnabled,
  readStdinJson,
  resolveScope,
  resolveServerUrl,
  resolveToken,
  runHookMain,
} from "../lib/loom-client.mjs";
import { reviewNotice } from "../lib/review-notice.mjs";
import { readJsonFile, tmpStatePath, writeJsonFile } from "../lib/tmp-state.mjs";

async function main() {
  if (!planeEnabled("memory")) return;
  const token = resolveToken();
  if (!token) return;

  const payload = await readStdinJson();
  const scope = resolveScope(payload.cwd);
  if (!scope.org || !scope.namespace) return;

  const serverUrl = resolveServerUrl();
  const key = `${serverUrl}|${scope.org}|${scope.namespace}`;
  const path = tmpStatePath("review-notice", key);
  const previous = readJsonFile(path, null);
  const counts = await postBounded(
    "conflicts.list",
    { org: scope.org, namespace: scope.namespace, count_only: true },
    { token, serverUrl },
  );
  if (counts?.total === 0) {
    writeJsonFile(path, { count: 0, notified_at: 0 });
    return;
  }
  const notice = reviewNotice({
    count: counts?.total,
    serverUrl,
    namespace: scope.namespace,
    previous,
  });
  if (!notice) return;

  writeJsonFile(path, notice.state);
  process.stdout.write(`${JSON.stringify({ systemMessage: notice.message })}\n`);
}

runHookMain(main);
