// A launcher that stops waiting for a hook before the hook's server has answered.
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const CLIENT = new URL("../lib/loom-client.mjs", import.meta.url).href;

/** Write a script to `dir` that runs `hook` on `payload` as loom-record does, waits `waitMs`
 *  for its answer, and prints the answers it got as JSON; its path. */
export function lateLauncher(dir, hook, payload, waitMs = 50) {
  const file = path.join(dir, "driver.mjs");
  const args = [JSON.stringify(payload), [pathToFileURL(hook).href]].map((v) => JSON.stringify(v)).join(", ");
  fs.writeFileSync(
    file,
    `import { runHooksTogether } from ${JSON.stringify(CLIENT)};
     process.stdout.write(JSON.stringify(await runHooksTogether(${args}, undefined, [${waitMs}])));\n`,
  );
  return file;
}
