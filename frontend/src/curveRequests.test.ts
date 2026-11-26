import { expect, it, vi } from "vitest";
import { ApiError } from "./client";
import { retryRead, withCurveSlot } from "./curveRequests";

it("uses two shared slots and drops obsolete reads while queued", async () => {
  const events: string[] = [];
  const finish: (() => void)[] = [];
  const hold = (name: string) => withCurveSlot(undefined, () => {
    events.push(name);
    return new Promise<void>((resolve) => finish.push(resolve));
  });
  const first = hold("curve");
  const second = hold("stats");
  const stale = new AbortController();
  const obsoleteRead = vi.fn();
  const cancelled = withCurveSlot(stale.signal, obsoleteRead);
  const next = hold("samples");
  await Promise.resolve();
  expect(events).toEqual(["curve", "stats"]);
  stale.abort();
  await expect(cancelled).rejects.toMatchObject({ name: "AbortError" });
  finish[1]();
  await second;
  expect(events).toEqual(["curve", "stats", "samples"]);
  finish[2]();
  finish[0]();
  await Promise.all([first, next]);
  expect(obsoleteRead).not.toHaveBeenCalled();
});

it("releases a failed read's slot and bounds retries for server contention", async () => {
  const busy = new ApiError("busy", 429, "curve_query_busy");
  await expect(withCurveSlot(undefined, async () => { throw busy; })).rejects.toBe(busy);
  expect(await withCurveSlot(undefined, async () => "next")).toBe("next");
  expect(retryRead(2, busy)).toBe(true);
  expect(retryRead(3, busy)).toBe(false);
  expect(retryRead(1, new ApiError("denied", 403))).toBe(false);
});
