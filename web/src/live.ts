// Live updates for the console. All pages in a tab share one event stream, and a page reloads once after
// a burst of events instead of once per event (one sweeper tick can send dozens of events in a few seconds).

import { API_URL } from "./api";

/** The event kinds the backend publishes (backend/src/undebit/agent/graph.py). */
export const EVENT_KINDS = ["triage", "proposal", "awaiting_approval", "executed", "reply"] as const;
export type EventKind = (typeof EVENT_KINDS)[number];

export interface StreamEvent {
  kind: string;
  case_id?: string;
}

export interface Stream {
  /** Calls onEvent for every event; returns a function that stops it. */
  subscribe(onEvent: (e: StreamEvent) => void): () => void;
}

/** The parts of EventSource used here (tests pass a fake). */
export interface Source {
  readonly readyState: number;
  addEventListener(type: string, listener: (event: MessageEvent) => void): void;
  close(): void;
}

const CLOSED = 2; // EventSource.CLOSED

export interface Debounced {
  (): void;
  cancel(): void;
}

/**
 * Trailing debounce: fn runs once, waitMs after the last call. While calls keep coming it still runs
 * every maxWaitMs, so a long burst cannot hold a page back for ever.
 */
export function debounce(fn: () => void, waitMs: number, maxWaitMs = Infinity): Debounced {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let first = 0; // time of the first call in this burst
  const later = (() => {
    const now = Date.now();
    if (timer === undefined) first = now;
    clearTimeout(timer);
    const delay = Math.max(0, Math.min(waitMs, first + maxWaitMs - now));
    timer = setTimeout(() => {
      timer = undefined;
      fn();
    }, delay);
  }) as Debounced;
  later.cancel = () => {
    clearTimeout(timer);
    timer = undefined;
  };
  return later;
}

/**
 * One stream for many subscribers: it opens with the first and closes when the last one leaves.
 * The browser reconnects a dropped stream by itself, but gives up after an error status (a 502 during
 * a deploy, say). Then this opens it again after retryMs, doubling the pause up to maxRetryMs.
 */
export function sharedStream(open: () => Source, retryMs = 5000, maxRetryMs = 60000): Stream {
  const subscribers = new Set<{ onEvent: (e: StreamEvent) => void }>();
  let source: Source | null = null;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let pause = retryMs;

  const deliver = (msg: MessageEvent) => {
    let data: unknown;
    try {
      data = JSON.parse(String(msg.data));
    } catch {
      return; // ignore malformed events
    }
    const caseId = (data as { case_id?: unknown } | null)?.case_id;
    const event: StreamEvent = { kind: msg.type, case_id: typeof caseId === "string" ? caseId : undefined };
    for (const s of [...subscribers]) s.onEvent(event);
  };

  const connect = () => {
    const s = open();
    source = s;
    for (const kind of EVENT_KINDS) s.addEventListener(kind, deliver);
    s.addEventListener("open", () => {
      pause = retryMs;
    });
    s.addEventListener("error", () => {
      if (s !== source || s.readyState !== CLOSED) return; // the browser is retrying by itself
      s.close();
      source = null;
      retry = setTimeout(() => {
        retry = undefined;
        if (subscribers.size > 0) connect();
      }, pause);
      pause = Math.min(pause * 2, maxRetryMs);
    });
  };

  return {
    subscribe(onEvent) {
      const entry = { onEvent };
      subscribers.add(entry);
      if (source === null && retry === undefined) connect();
      return () => {
        if (!subscribers.delete(entry) || subscribers.size > 0) return;
        source?.close();
        source = null;
        clearTimeout(retry);
        retry = undefined;
        pause = retryMs;
      };
    },
  };
}

export interface WatchOptions {
  /** Only events about this case. */
  caseId?: string;
  /** Quiet time after the last event before the reload (default 1.5 s). */
  waitMs?: number;
  /** Reload at least this often while events keep coming (default 10 s). */
  maxWaitMs?: number;
}

/** Calls reload once after a burst of events of the given kinds; returns a function that stops it. */
export function watch(
  stream: Stream,
  kinds: readonly EventKind[],
  reload: () => void,
  { caseId, waitMs = 1500, maxWaitMs = 10000 }: WatchOptions = {},
): () => void {
  const later = debounce(reload, waitMs, maxWaitMs);
  const wanted: readonly string[] = kinds;
  const stop = stream.subscribe((e) => {
    if (wanted.includes(e.kind) && (caseId === undefined || e.case_id === caseId)) later();
  });
  return () => {
    stop();
    later.cancel();
  };
}

// The tab's one stream; it opens when the first page starts watching.
const tabStream = sharedStream(() => new EventSource(`${API_URL}/v1/stream`));

/** Reloads once after a burst of live events of these kinds (see watch); returns a function that stops it. */
export function reloadOn(kinds: readonly EventKind[], reload: () => void, options?: WatchOptions): () => void {
  return watch(tabStream, kinds, reload, options);
}
