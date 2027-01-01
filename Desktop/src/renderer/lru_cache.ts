export interface CloseableBitmap {
  readonly width: number;
  readonly height: number;
  close(): void;
}

export interface LruCacheStats {
  size: number;
  capacity: number;
  hits: number;
  misses: number;
  evictions: number;
  closedCount: number;
}

export const DEFAULT_BITMAP_LRU_CAPACITY = 24;

/**
 * Bounded LRU cache for decoded `ImageBitmap` spritesheets and frames.
 * Explicitly calls `bitmap.close()` on LRU eviction, same-key replacement,
 * `delete()`, and `clear()` to prevent GPU/VRAM leaks during long sessions.
 */
export class ImageBitmapLruCache<T extends CloseableBitmap = CloseableBitmap> {
  readonly capacity: number;
  private readonly entries = new Map<string, T>();
  private hits = 0;
  private misses = 0;
  private evictions = 0;
  private closedCount = 0;

  constructor(capacity = DEFAULT_BITMAP_LRU_CAPACITY) {
    if (!Number.isInteger(capacity) || capacity < 1) {
      throw new RangeError("ImageBitmapLruCache capacity must be an integer >= 1");
    }
    this.capacity = capacity;
  }

  get size(): number {
    return this.entries.size;
  }

  has(key: string): boolean {
    return this.entries.has(key);
  }

  get(key: string): T | undefined {
    const found = this.entries.get(key);
    if (!found) {
      this.misses += 1;
      return undefined;
    }
    this.hits += 1;
    this.entries.delete(key);
    this.entries.set(key, found);
    return found;
  }

  set(key: string, bitmap: T): void {
    const existing = this.entries.get(key);
    if (existing !== undefined) {
      this.entries.delete(key);
      if (existing !== bitmap) {
        this.safeClose(existing);
      }
    }

    this.entries.set(key, bitmap);

    while (this.entries.size > this.capacity) {
      const oldestKey = this.entries.keys().next().value;
      if (oldestKey === undefined) {
        break;
      }
      const evicted = this.entries.get(oldestKey);
      this.entries.delete(oldestKey);
      if (evicted !== undefined) {
        this.evictions += 1;
        this.safeClose(evicted);
      }
    }
  }

  delete(key: string): boolean {
    const existing = this.entries.get(key);
    if (existing === undefined) {
      return false;
    }
    this.entries.delete(key);
    this.safeClose(existing);
    return true;
  }

  clear(): void {
    for (const bitmap of this.entries.values()) {
      this.safeClose(bitmap);
    }
    this.entries.clear();
  }

  keys(): string[] {
    return [...this.entries.keys()];
  }

  getStats(): LruCacheStats {
    return {
      size: this.entries.size,
      capacity: this.capacity,
      hits: this.hits,
      misses: this.misses,
      evictions: this.evictions,
      closedCount: this.closedCount,
    };
  }

  private safeClose(bitmap: T): void {
    this.closedCount += 1;
    try {
      bitmap.close();
    } catch {
      // Ignore already-closed or detached bitmap errors cleanly.
    }
  }
}
