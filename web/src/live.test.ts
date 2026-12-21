import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { debounce, EVENT_KINDS, sharedStream, watch, type Source, type StreamEvent } from "./live";

/** A stand-in for EventSource that the test drives by hand. */
class FakeSource implements Source {
  readyState = 0; // connecting
  closed = false;
  private listeners = new Map<string, ((event: MessageEvent) => void)[]>();

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close(): void {
    this.closed = true;
    this.readyState = 2;
  }

  private fire(type: string, data = ""): void {
    for (const fn of this.listeners.get(type) ?? []) fn(new MessageEvent(type, { data }));
  }

  /** The server sends an event, as app.py does: the kind is the event name and is also in the data. */
  send(kind: string, body: Record<string, unknown> | string): void {
    this.fire(kind, typeof body === "string" ? body : JSON.stringify({ kind, ...body }));
  }

  connected(): void {
    this.readyState = 1;
    this.fire("open");
  }

  /** The connection dropped: the browser reconnects by itself. */
  dropped(): void {
    this.readyState = 0;
    this.fire("error");
  }

  /** An error status such as 502: the browser gives up. */
  refused(): void {
    this.readyState = 2;
    this.fire("error");
  }
}

function setup() {
  const sources: FakeSource[] = [];
  const stream = sharedStream(() => {
    const s = new FakeSource();
    sources.push(s);
    return s;
  });
  return { stream, sources };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("debounce", () => {
  it("runs once, waitMs after the last call of a burst", () => {
    const fn = vi.fn();
    const later = debounce(fn, 1500);
    later();
    vi.advanceTimersByTime(500);
    later();
    vi.advanceTimersByTime(900);
    later();
    vi.advanceTimersByTime(1499);
    expect(fn).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(fn).toHaveBeenCalledTimes(1);

    later(); // a later burst runs again
    vi.advanceTimersByTime(1500);
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("still runs every maxWaitMs while calls keep coming", () => {
    const fn = vi.fn();
    const later = debounce(fn, 1500, 10000);
    for (let t = 0; t < 25000; t += 1000) {
      later();
      vi.advanceTimersByTime(1000);
    }
    expect(fn).toHaveBeenCalledTimes(2); // at 10 s and at 20 s
    vi.advanceTimersByTime(1500);
    expect(fn).toHaveBeenCalledTimes(3); // once more after the calls stop
  });

  it("drops the pending call on cancel", () => {
    const fn = vi.fn();
    const later = debounce(fn, 1500);
    later();
    later.cancel();
    vi.advanceTimersByTime(5000);
    expect(fn).not.toHaveBeenCalled();
  });
});

describe("sharedStream", () => {
  it("opens one source for all subscribers and closes it when the last one leaves", () => {
    const { stream, sources } = setup();
    const stopA = stream.subscribe(() => {});
    const stopB = stream.subscribe(() => {});
    expect(sources).toHaveLength(1);

    stopA();
    stopA(); // a second call changes nothing
    expect(sources[0].closed).toBe(false);
    stopB();
    expect(sources[0].closed).toBe(true);

    stream.subscribe(() => {});
    expect(sources).toHaveLength(2);
    expect(sources[1].closed).toBe(false);
  });

  it("gives every subscriber each event with its kind and case", () => {
    const { stream, sources } = setup();
    const a: StreamEvent[] = [];
    const b: StreamEvent[] = [];
    stream.subscribe((e) => a.push(e));
    stream.subscribe((e) => b.push(e));
    sources[0].send("triage", { case_id: "case_1", route: "upi" });
    sources[0].send("reply", "not json");
    expect(a).toEqual([{ kind: "triage", case_id: "case_1" }]);
    expect(b).toEqual(a);
  });

  it("opens the stream again after the browser gives up, waiting longer each time", () => {
    const { stream, sources } = setup();
    stream.subscribe(() => {});
    sources[0].refused();
    expect(sources[0].closed).toBe(true);
    stream.subscribe(() => {}); // a new page waits for the same retry
    vi.advanceTimersByTime(4999);
    expect(sources).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(sources).toHaveLength(2);

    sources[1].refused();
    vi.advanceTimersByTime(9999);
    expect(sources).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(sources).toHaveLength(3);

    sources[2].connected(); // a good connection resets the pause
    sources[2].refused();
    vi.advanceTimersByTime(5000);
    expect(sources).toHaveLength(4);
  });

  it("leaves a dropped connection to the browser", () => {
    const { stream, sources } = setup();
    stream.subscribe(() => {});
    sources[0].dropped();
    vi.advanceTimersByTime(120000);
    expect(sources).toHaveLength(1);
    expect(sources[0].closed).toBe(false);
  });

  it("does not open the stream again once everyone has left", () => {
    const { stream, sources } = setup();
    const stop = stream.subscribe(() => {});
    sources[0].refused();
    stop();
    vi.advanceTimersByTime(120000);
    expect(sources).toHaveLength(1);
  });
});

describe("watch", () => {
  it("reloads once after a sweeper tick's burst, not once per event", () => {
    // Measured live: one tick sent 41 events for 11 cases in 3.3 s.
    const { stream, sources } = setup();
    const reload = vi.fn();
    watch(stream, EVENT_KINDS, reload);
    for (let i = 0; i < 41; i++) {
      sources[0].send(EVENT_KINDS[i % EVENT_KINDS.length], { case_id: `case_${i % 11}` });
      vi.advanceTimersByTime(80);
    }
    expect(reload).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1500);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("reloads only for the kinds and the case it watches", () => {
    const { stream, sources } = setup();
    const approvals = vi.fn();
    const detail = vi.fn();
    watch(stream, ["awaiting_approval", "executed", "reply"], approvals);
    watch(stream, EVENT_KINDS, detail, { caseId: "case_1", waitMs: 300 });
    expect(sources).toHaveLength(1);

    sources[0].send("triage", { case_id: "case_2" });
    sources[0].send("proposal", { case_id: "case_2" });
    vi.advanceTimersByTime(5000);
    expect(approvals).not.toHaveBeenCalled();
    expect(detail).not.toHaveBeenCalled();

    sources[0].send("triage", { case_id: "case_1" });
    vi.advanceTimersByTime(300);
    expect(detail).toHaveBeenCalledTimes(1); // prompt for its own case
    expect(approvals).not.toHaveBeenCalled();

    sources[0].send("awaiting_approval", { case_id: "case_1" });
    vi.advanceTimersByTime(1500);
    expect(approvals).toHaveBeenCalledTimes(1);
    expect(detail).toHaveBeenCalledTimes(2);
  });

  it("drops a pending reload when stopped, and the last stop closes the stream", () => {
    const { stream, sources } = setup();
    const reload = vi.fn();
    const stop = watch(stream, EVENT_KINDS, reload);
    sources[0].send("reply", { case_id: "case_1" });
    stop();
    vi.advanceTimersByTime(5000);
    expect(reload).not.toHaveBeenCalled();
    expect(sources[0].closed).toBe(true);
  });
});
