// The order pages, as strings of HTML.

import { type Order, cancelOrder, fetchOrder, fetchOrders } from "./api";
import { capitalize, formatDay, formatPrice, shortName } from "./format";

function row(cells: string[]): string {
  return `<tr>${cells.map((cell) => `<td>${cell}</td>`).join("")}</tr>`;
}

export function orderRow(order: Order): string {
  const price = formatPrice(order.cents);
  return row([order.id, shortName(order.customer), capitalize(order.status), price]);
}

export function orderTable(orders: Order[]): string {
  return `<table>${orders.map(orderRow).join("")}</table>`;
}

export function emptyNotice(status: string): string {
  return `<p>No ${status} orders</p>`;
}

export async function listPage(status: string, now: Date): Promise<string> {
  const orders = await fetchOrders(status);
  const body = orders.length ? orderTable(orders) : emptyNotice(status);
  return `<h1>${capitalize(status)} orders, ${formatDay(now)}</h1>${body}`;
}

export async function orderPage(id: string): Promise<string> {
  const order = await fetchOrder(id);
  return `<h1>Order ${order.id}</h1><p>${formatPrice(order.cents)}</p>`;
}

export async function cancelPage(id: string): Promise<string> {
  const order = await fetchOrder(id);
  const cents = await cancelOrder(order.id);
  return `<p>Order ${order.id} is cancelled. You get ${formatPrice(cents)} back.</p>`;
}
