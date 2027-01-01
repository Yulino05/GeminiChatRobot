interface DecodeRequestMessage {
  id: number;
  url: string;
}

interface DecodeResponseSuccess {
  id: number;
  ok: true;
  bitmap: ImageBitmap;
}

interface DecodeResponseError {
  id: number;
  ok: false;
  error: string;
}

type DecodeResponseMessage = DecodeResponseSuccess | DecodeResponseError;

interface WorkerScopeLike {
  onmessage: ((event: MessageEvent<DecodeRequestMessage>) => void) | null;
  postMessage(message: DecodeResponseMessage, transfer?: Transferable[]): void;
}

export function isSafeLocalAssetUrl(url: string): boolean {
  const trimmed = url.trim();
  if (!trimmed) {
    return false;
  }
  if (
    trimmed.startsWith("./") ||
    trimmed.startsWith("../") ||
    trimmed.startsWith("/assets/") ||
    trimmed.startsWith("blob:") ||
    trimmed.startsWith("data:image/") ||
    trimmed.startsWith("asset:") ||
    trimmed.startsWith("tauri:")
  ) {
    return true;
  }
  try {
    const parsed = new URL(trimmed);
    const host = parsed.hostname.toLowerCase();
    if (
      (parsed.protocol === "http:" || parsed.protocol === "https:") &&
      (host === "asset.localhost" || host === "tauri.localhost")
    ) {
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

const workerScope = globalThis as unknown as WorkerScopeLike;

if (typeof workerScope.postMessage === "function" && typeof window === "undefined") {
  workerScope.onmessage = (event: MessageEvent<DecodeRequestMessage>) => {
    const { id, url } = event.data;
    void decodeInWorker(id, url);
  };
}

async function decodeInWorker(id: number, url: string): Promise<void> {
  if (!isSafeLocalAssetUrl(url)) {
    workerScope.postMessage({
      id,
      ok: false,
      error: "Rejected non-local asset URL",
    });
    return;
  }

  try {
    const response = await fetch(url);
    if (!response.ok) {
      workerScope.postMessage({
        id,
        ok: false,
        error: `Asset decode status ${response.status}`,
      });
      return;
    }
    const blob = await response.blob();
    const bitmap = await createImageBitmap(blob);
    workerScope.postMessage({ id, ok: true, bitmap }, [bitmap]);
  } catch (err) {
    workerScope.postMessage({
      id,
      ok: false,
      error: err instanceof Error ? err.message : String(err),
    });
  }
}
