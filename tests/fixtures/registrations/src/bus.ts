import { EventEmitter } from "node:events";

type Handler = (...args: unknown[]) => void;

export class Bus {
  private handlers: Handler[] = [];
  #late = new Set<Handler>();

  subscribe(handler: Handler): void {
    this.handlers.push(handler as Handler);
    this.#late.add(handler);
  }

  addHandler = (handler: Handler): void => {
    this.handlers.unshift(handler);
  };

  start(): void {
    this.handlers.push(this.log, this.start);
    for (const handler of this.handlers) handler("start");
    this.#late.forEach((handler) => handler("late"));
    this.handlers.forEach(function (handler) {
      handler("again");
    });
    for (const handler of this.handlers) console.log(handler.name);
  }

  log(): void {}
}

export const bus = new Bus();
export const events = new EventEmitter();
const hooks: Handler[] = [];

export function onExit(hook: Handler): void {
  hooks.push(hook);
}

export function shutdown(): void {
  for (const hook of hooks) hook();
  events.emit("closed");
}

function flush(): void {}
hooks.push(flush);
events.emit("loaded");
