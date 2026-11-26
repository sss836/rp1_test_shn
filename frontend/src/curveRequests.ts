import { ApiError } from "./client";

// Curves, statistics, samples and exports share the API's two DuckDB slots.
const waiting = new Set<() => void>();
let active = 0;

export async function withCurveSlot<T>(signal: AbortSignal | undefined, read: () => Promise<T>): Promise<T> {
  signal?.throwIfAborted();
  await new Promise<void>((resolve, reject) => {
    function cancel() {
      waiting.delete(start);
      reject(signal?.reason);
    }
    function start() {
      waiting.delete(start);
      signal?.removeEventListener("abort", cancel);
      active++;
      resolve();
    }
    if (active < 2) start();
    else {
      waiting.add(start);
      signal?.addEventListener("abort", cancel, { once: true });
    }
  });
  try {
    signal?.throwIfAborted();
    return await read();
  } finally {
    active--;
    waiting.values().next().value?.();
  }
}

// A busy server may be serving another user. React Query releases our slot
// before backing off. For other failures the platform allows its usual retry.
export function retryRead(failures: number, error: Error) {
  const busy = error instanceof ApiError && error.status === 429 && error.code === "curve_query_busy";
  return failures < (busy ? 3 : 1);
}
