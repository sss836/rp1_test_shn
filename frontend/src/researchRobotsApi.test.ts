import { afterEach, expect, it, vi } from "vitest";
import { researchRobotsApi } from "./researchRobotsApi";

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers(); });

it("uses the scoped research endpoint and expires a stalled response body", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, text: () => new Promise<string>(() => {}) } as Response);
  vi.stubGlobal("fetch", fetchMock);
  const result = researchRobotsApi.list().catch((error: unknown) => error);
  const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(url).toBe("/api/v1/whole-machine/robots?include_registered=true");
  expect(init.cache).toBe("no-store");
  expect(init.credentials).toBe("include");
  await vi.advanceTimersByTimeAsync(12_000);
  expect(await result).toMatchObject({ status: 504, code: "request_timeout" });
  expect(init.signal?.aborted).toBe(true);
  expect(vi.getTimerCount()).toBe(0);
});
