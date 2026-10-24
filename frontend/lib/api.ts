import type { LoopParams, RouteFeatureCollection } from "./types";

const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

const RETRY_DELAY_MS = 2500;

const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const id = setTimeout(resolve, ms);
    signal?.addEventListener("abort", () => {
      clearTimeout(id);
      reject(new DOMException("Aborted", "AbortError"));
    });
  });

export async function requestLoop(
  params: LoopParams,
  signal?: AbortSignal,
  attempt = 0
): Promise<RouteFeatureCollection> {
  const res = await fetch(`${API_URL}/api/route/loop`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
    signal,
  });

  // 503 = API is up but its graph is still loading (e.g. right after a
  // restart). Give it a moment and try once more before surfacing the error.
  if (res.status === 503 && attempt === 0) {
    await sleep(RETRY_DELAY_MS, signal);
    return requestLoop(params, signal, attempt + 1);
  }

  if (!res.ok) {
    let detail = `Routing failed (${res.status})`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* non-JSON error body */
    }
    throw new Error(detail);
  }
  return (await res.json()) as RouteFeatureCollection;
}
