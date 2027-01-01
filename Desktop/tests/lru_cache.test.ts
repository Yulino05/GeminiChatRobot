import { describe, expect, it, vi } from "vitest";
import {
  DEFAULT_BITMAP_LRU_CAPACITY,
  ImageBitmapLruCache,
  type CloseableBitmap,
} from "../src/renderer/lru_cache";

function makeFakeBitmap(id: string): CloseableBitmap & {
  id: string;
  closed: boolean;
  closeSpy: ReturnType<typeof vi.fn>;
} {
  const closeSpy = vi.fn();
  const obj = {
    id,
    width: 600,
    height: 400,
    closed: false,
    closeSpy,
    close() {
      obj.closed = true;
      closeSpy();
    },
  };
  return obj;
}

describe("ImageBitmapLruCache", () => {
  it("defaults to capacity 24 and rejects invalid capacities", () => {
    const cache = new ImageBitmapLruCache();
    expect(cache.capacity).toBe(DEFAULT_BITMAP_LRU_CAPACITY);
    expect(cache.capacity).toBe(24);
    expect(() => new ImageBitmapLruCache(0)).toThrow(RangeError);
    expect(() => new ImageBitmapLruCache(-2)).toThrow(RangeError);
  });

  it("evicts least-recently-used entries and explicitly calls bitmap.close()", () => {
    const cache = new ImageBitmapLruCache(3);
    const a = makeFakeBitmap("a");
    const b = makeFakeBitmap("b");
    const c = makeFakeBitmap("c");
    const d = makeFakeBitmap("d");

    cache.set("a", a);
    cache.set("b", b);
    cache.set("c", c);

    // Promote 'a' so 'b' becomes LRU
    expect(cache.get("a")).toBe(a);
    cache.set("d", d);

    expect(cache.has("b")).toBe(false);
    expect(cache.has("a")).toBe(true);
    expect(cache.has("c")).toBe(true);
    expect(cache.has("d")).toBe(true);

    expect(b.closed).toBe(true);
    expect(b.closeSpy).toHaveBeenCalledTimes(1);
    expect(a.closed).toBe(false);
    expect(c.closed).toBe(false);
    expect(d.closed).toBe(false);

    const stats = cache.getStats();
    expect(stats.size).toBe(3);
    expect(stats.evictions).toBe(1);
    expect(stats.closedCount).toBe(1);
    expect(stats.hits).toBe(1);
  });

  it("calls bitmap.close() on same-key replacement, delete(), and clear()", () => {
    const cache = new ImageBitmapLruCache(4);
    const first = makeFakeBitmap("first");
    const replacement = makeFakeBitmap("replacement");
    const other = makeFakeBitmap("other");

    cache.set("k1", first);
    cache.set("k1", replacement);
    expect(first.closeSpy).toHaveBeenCalledTimes(1);
    expect(replacement.closeSpy).not.toHaveBeenCalled();

    // Setting identical instance does not self-close
    cache.set("k1", replacement);
    expect(replacement.closeSpy).not.toHaveBeenCalled();

    cache.set("k2", other);
    expect(cache.delete("k2")).toBe(true);
    expect(other.closeSpy).toHaveBeenCalledTimes(1);
    expect(cache.delete("missing")).toBe(false);

    cache.clear();
    expect(replacement.closeSpy).toHaveBeenCalledTimes(1);
    expect(cache.size).toBe(0);
    expect(cache.getStats().closedCount).toBe(3);
  });
});
