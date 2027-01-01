import type { CloseableBitmap } from "./lru_cache";
import { isSafeLocalAssetUrl } from "./decode_worker";

export interface BitmapDecodeClient {
  decode(url: string): Promise<CloseableBitmap>;
  dispose(): void;
}

interface PendingJob {
  resolve: (bitmap: CloseableBitmap) => void;
  reject: (reason: Error) => void;
}

interface WorkerResponse {
  id: number;
  ok: boolean;
  bitmap?: ImageBitmap;
  error?: string;
}

export class WorkerBitmapDecodeClient implements BitmapDecodeClient {
  private worker: Worker | null = null;
  private workerFailed = false;
  private disposed = false;
  private nextId = 1;
  private readonly pendingById = new Map<number, PendingJob>();
  private readonly inFlightByUrl = new Map<string, Promise<CloseableBitmap>>();

  decode(url: string): Promise<CloseableBitmap> {
    if (this.disposed) {
      return Promise.reject(new Error("BitmapDecodeClient has been disposed"));
    }
    if (!isSafeLocalAssetUrl(url)) {
      return Promise.reject(new Error(`Unsafe asset URL rejected: ${url}`));
    }

    const existing = this.inFlightByUrl.get(url);
    if (existing) {
      return existing;
    }

    const promise = this.decodeInternal(url).finally(() => {
      this.inFlightByUrl.delete(url);
    });
    this.inFlightByUrl.set(url, promise);
    return promise;
  }

  dispose(): void {
    this.disposed = true;
    if (this.worker) {
      this.worker.terminate();
      this.worker = null;
    }
    const err = new Error("BitmapDecodeClient disposed");
    for (const job of this.pendingById.values()) {
      job.reject(err);
    }
    this.pendingById.clear();
    this.inFlightByUrl.clear();
  }

  private async decodeInternal(url: string): Promise<CloseableBitmap> {
    const worker = this.ensureWorker();
    if (worker) {
      try {
        return await this.decodeViaWorker(worker, url);
      } catch {
        // Fallback to main thread when worker fails to load in restricted WebView environments.
      }
    }
    return this.decodeOnMainThread(url);
  }

  private ensureWorker(): Worker | null {
    if (this.workerFailed || this.disposed) {
      return null;
    }
    if (this.worker) {
      return this.worker;
    }
    if (
      typeof Worker === "undefined" ||
      typeof createImageBitmap !== "function"
    ) {
      this.workerFailed = true;
      return null;
    }

    try {
      const worker = new Worker(
        new URL("./decode_worker.ts", import.meta.url),
        { type: "module" },
      );
      worker.onmessage = (event: MessageEvent<WorkerResponse>) => {
        const msg = event.data;
        const pending = this.pendingById.get(msg.id);
        if (!pending) {
          if (msg.bitmap) {
            msg.bitmap.close();
          }
          return;
        }
        this.pendingById.delete(msg.id);
        if (msg.ok && msg.bitmap) {
          pending.resolve(msg.bitmap);
        } else {
          pending.reject(new Error(msg.error ?? "Worker decode failed"));
        }
      };
      worker.onerror = () => {
        this.workerFailed = true;
        if (this.worker === worker) {
          this.worker.terminate();
          this.worker = null;
        }
        const err = new Error("Decode worker encountered an error");
        for (const job of this.pendingById.values()) {
          job.reject(err);
        }
        this.pendingById.clear();
      };
      this.worker = worker;
      return worker;
    } catch {
      this.workerFailed = true;
      return null;
    }
  }

  private decodeViaWorker(worker: Worker, url: string): Promise<CloseableBitmap> {
    const id = this.nextId;
    this.nextId += 1;
    return new Promise<CloseableBitmap>((resolve, reject) => {
      this.pendingById.set(id, { resolve, reject });
      worker.postMessage({ id, url });
    });
  }

  private async decodeOnMainThread(url: string): Promise<CloseableBitmap> {
    if (typeof Image === "undefined") {
      throw new Error("Image decoding unavailable in current environment");
    }
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.decoding = "async";
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error(`Failed to load image asset: ${url}`));
      el.src = url;
    });

    if (typeof createImageBitmap === "function") {
      return createImageBitmap(img);
    }

    const canvas = document.createElement("canvas");
    canvas.width = img.naturalWidth || img.width || 1;
    canvas.height = img.naturalHeight || img.height || 1;
    const ctx = canvas.getContext("2d");
    if (ctx) {
      ctx.drawImage(img, 0, 0);
    }
    return {
      width: canvas.width,
      height: canvas.height,
      close(): void {
        canvas.width = 0;
        canvas.height = 0;
      },
      // Attach backing element for drawImage fallback in non-ImageBitmap runtimes.
      _canvas: canvas,
    } as CloseableBitmap;
  }
}
