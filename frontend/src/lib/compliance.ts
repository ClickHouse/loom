// The evidence pack's window and sizes, as `loom compliance export` reads them: a start day
// is its 00:00 UTC, and an end day is covered whole, so the window ends at the next day's
// 00:00 UTC (the end is excluded).
import { SECTIONS, type ComplianceExportInput } from "../api/compliance";

const DAY = /^(\d{4})-(\d{2})-(\d{2})$/;
const DAY_MS = 86_400_000;
const UNITS = ["KiB", "MiB", "GiB", "TiB"] as const;

/** The UTC day `at` falls on, as `YYYY-MM-DD`. */
export function utcDay(at: Date): string {
  return at.toISOString().slice(0, 10);
}

function dayStart(day: string): number | null {
  const m = DAY.exec(day);
  if (!m) return null;
  const at = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return Number.isNaN(at) ? null : at;
}

/** [since, until) of a start and an end day, as ISO 8601 in UTC; null for a day that is
 *  none, or an end before the start. */
export function windowOf(from: string, to: string): { since: string; until: string } | null {
  const start = dayStart(from);
  const end = dayStart(to);
  if (start === null || end === null || end < start) return null;
  return { since: new Date(start).toISOString(), until: new Date(end + DAY_MS).toISOString() };
}

/** The last 30 days, today (UTC) included. */
export function defaultDays(now: Date = new Date()): { from: string; to: string } {
  return { from: utcDay(new Date(now.getTime() - 29 * DAY_MS)), to: utcDay(now) };
}

/** `value` as one shell word: quoted unless it holds only characters no shell reads. */
function shellWord(value: string): string {
  return /^[\w.@:+-]+$/.test(value) ? value : `'${value.replaceAll("'", `'\\''`)}'`;
}

/** The command that writes the same pack from a terminal: the org and the window's days,
 *  the sections when some are left out, and the read rows when the plan adds them. */
export function cliCommand(from: string, to: string, body: ComplianceExportInput): string {
  const args = [`--org ${shellWord(body.org)}`, `--from ${from}`, `--to ${to}`];
  const sections = body.sections ?? SECTIONS;
  if (sections.length < SECTIONS.length) args.push(`--sections ${sections.join(",")}`);
  if (body.read_rows) args.push("--read-rows");
  return `loom compliance export ${args.join(" ")}`;
}

/** '812 KiB', '1.4 GiB': binary units, one decimal from MiB up, as the server says sizes. */
export function readableBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  let value = n;
  for (let i = 0; i < UNITS.length; i++) {
    value /= 1024;
    if (value < 1024 || i === UNITS.length - 1)
      return i === 0 ? `${value.toFixed(0)} KiB` : `${value.toFixed(1)} ${UNITS[i]}`;
  }
  return `${n} B`;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "1 Jan 2026 00:00 UTC". */
export function utcMinute(iso: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  const two = (n: number) => String(n).padStart(2, "0");
  return `${at.getUTCDate()} ${MONTHS[at.getUTCMonth()]} ${at.getUTCFullYear()} ${two(at.getUTCHours())}:${two(at.getUTCMinutes())} UTC`;
}

/** The pack's file name, as the server names it. */
export function packFilename(org: string, since: string, until: string): string {
  const day = (iso: string) => iso.slice(0, 10).replaceAll("-", "");
  return `evidence-${org}-${day(since)}-${day(until)}.zip`;
}

// A whole pack ends in the zip's end-of-central-directory record: 22 bytes, no archive
// comment, which only a stream that reached its end carries.
const END_RECORD = 22;

/** The last bytes of a pack once `chunk` follows `tail`: at most the end record's 22. */
export function packTail(tail: Uint8Array, chunk: Uint8Array): Uint8Array {
  const last = chunk.subarray(Math.max(0, chunk.length - END_RECORD));
  const joined = new Uint8Array(tail.length + last.length);
  joined.set(tail);
  joined.set(last, tail.length);
  return joined.subarray(Math.max(0, joined.length - END_RECORD));
}

/** Whether a pack's last bytes are its end record: `PK\x05\x06`, and no comment after. */
export function endsWhole(tail: Uint8Array): boolean {
  return (
    tail.length === END_RECORD &&
    tail[0] === 0x50 &&
    tail[1] === 0x4b &&
    tail[2] === 0x05 &&
    tail[3] === 0x06 &&
    tail[20] === 0 &&
    tail[21] === 0
  );
}
