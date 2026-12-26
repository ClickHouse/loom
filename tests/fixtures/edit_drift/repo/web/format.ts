// How the order pages write amounts, dates and names.

const CENTS = 100;
const DAY_MS = 86_400_000;

export function pad(value: number, width = 2): string {
  return String(value).padStart(width, "0");
}

/** 1234 cents as "12.34". */
export function formatAmount(cents: number): string {
  const whole = Math.trunc(cents / CENTS);
  return `${whole}.${pad(Math.abs(cents % CENTS))}`;
}

export function formatPrice(cents: number, currency = "EUR"): string {
  return `${formatAmount(cents)} ${currency}`;
}

/** The date as the page shows it: 2024-03-09. */
export function formatDay(date: Date): string {
  const month = pad(date.getUTCMonth() + 1);
  return `${date.getUTCFullYear()}-${month}-${pad(date.getUTCDate())}`;
}

export function daysBetween(from: Date, to: Date): number {
  return Math.floor((to.getTime() - from.getTime()) / DAY_MS);
}

/** "today", "yesterday", else the date. */
export function relativeDay(date: Date, now: Date): string {
  const days = daysBetween(date, now);
  if (days === 0) return "today";
  if (days === 1) return "yesterday";
  return formatDay(date);
}

export function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function shortName(customer: string): string {
  const [first, ...rest] = customer.split(" ");
  return rest.length ? `${first} ${rest[rest.length - 1].charAt(0)}.` : first;
}
