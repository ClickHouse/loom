import tracker, { type Tracker } from "@acme/tracker";
import { bus, events as busEvents } from "../bus";
import * as api from "../bus.js";
import { audit } from "./audit";
import { Ledger } from "./ledger";

export class Refunds extends Ledger {
  constructor(private store: Store, private raw: EventEmitter) {
    super();
    busEvents.on("closed", this.close.bind(this));
    busEvents.once("loaded", Refunds.load);
    api.events.addListener("closed", audit);
    this.store.prependListener("saved", this.close);
    this.raw.on("saved", this.close);
    this.on("refunded", this.record);
    bus.subscribe(this.close);
    tracker.observe(audit as Tracker);
  }

  close(): void {
    this.emit("refunded", 1);
    this.store?.emit(`saved`);
  }

  static load(): void {}
}

function notify(): void {}

export function wire(store: Store, events, el): void {
  store.on("saved", notify);
  events.on("closed", notify);
  $(el).on("click", notify);
  process.on("exit", notify);
  window.addEventListener("resize", notify, { passive: true });
}

export function nothing(name: string, handler: Handler): void {
  busEvents.on("closed", () => notify());
  busEvents.on("closed", function done() {});
  busEvents.on(name, notify);
  busEvents.on(`closed-${name}`, notify);
  busEvents.on("clo\sed", notify);
  busEvents.on("closed", handler);
  busEvents.on("closed", this.missing.deep);
  busEvents.emit(name);
  bus.subscribe(Ledger);
  // busEvents.on("closed", notify);
  console.log('busEvents.on("closed", notify)');
}
