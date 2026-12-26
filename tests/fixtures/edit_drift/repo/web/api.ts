// The calls the order pages make to the server.

export interface Order {
  id: string;
  customer: string;
  status: string;
  cents: number;
}

const BASE = "/api";
const RETRIES = 2;

export class ApiError extends Error {
  constructor(readonly status: number) {
    super(`the server answered ${status}`);
  }
}

/** One request, sent again when the server is busy. */
export async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  for (let attempt = 0; ; attempt += 1) {
    const response = await fetch(`${BASE}${path}`, init);
    if (response.ok) return (await response.json()) as T;
    if (response.status !== 503 || attempt === RETRIES) throw new ApiError(response.status);
  }
}

export async function fetchOrder(id: string): Promise<Order> {
  return requestJson<Order>(`/orders/${encodeURIComponent(id)}`);
}

export async function fetchOrders(status: string): Promise<Order[]> {
  return requestJson<Order[]>(`/orders?status=${status}`);
}

export async function cancelOrder(id: string): Promise<number> {
  const path = `/orders/${encodeURIComponent(id)}/cancel`;
  const answer = await requestJson<{ cents: number }>(path, { method: "POST" });
  return answer.cents;
}

/** The waiting orders, asked for every few seconds until `stop` says so. */
export async function pollOrders(seen: (orders: Order[]) => void, stop: () => boolean) {
  while (!stop()) {
    seen(await fetchOrders("new"));
    await new Promise((resolve) => setTimeout(resolve, 5_000));
  }
}
