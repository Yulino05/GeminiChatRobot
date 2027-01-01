import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const DESKTOP_ROOT = path.resolve(THIS_DIR, "..");
const SRC_ROOT = path.join(DESKTOP_ROOT, "src");

function collectFiles(dir: string): string[] {
  const results: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...collectFiles(full));
    } else if (entry.isFile()) {
      results.push(full);
    }
  }
  return results;
}

describe("frontend security and offline architecture boundary", () => {
  it("contains zero tokens, discovery paths, SQLite references, direct bridge calls, CDN links, or model-version strings", () => {
    const files = [
      path.join(DESKTOP_ROOT, "index.html"),
      ...collectFiles(SRC_ROOT),
    ];
    expect(files.length).toBeGreaterThan(5);

    const forbiddenPatterns: Array<{ label: string; regex: RegExp }> = [
      { label: "Bearer auth header", regex: /Authorization\s*:\s*Bearer|\bBearer\s+/i },
      { label: "desktop_bridge.json discovery file", regex: /desktop_bridge\.json/i },
      { label: "supervisor_ipc.json discovery file", regex: /supervisor_ipc\.json/i },
      { label: ".env reference", regex: /(?:^|[\s"'`/\\])\.env\b/i },
      { label: "SQLite DB filename", regex: /\b(?:memory|knowledge)\.db\b/i },
      { label: "SQLite driver reference", regex: /\b(?:sqlite3|rusqlite)\b/i },
      { label: "Direct loopback bridge URL", regex: /127\.0\.0\.1|\/api\/v1\//i },
      { label: "Direct browser WebSocket", regex: /\bnew\s+WebSocket\b/ },
      {
        label: "External CDN or Google Fonts URL",
        regex: /https?:\/\/(?!asset\.localhost|tauri\.localhost|www\.w3\.org\/2000\/svg\b)/i,
      },
      { label: "Hardcoded model version", regex: /gemini[-_.:/\s]*v?\d/i },
    ];

    const violations: string[] = [];

    for (const file of files) {
      const rel = path.relative(DESKTOP_ROOT, file).replace(/\\/g, "/");
      const content = fs.readFileSync(file, "utf8");
      for (const rule of forbiddenPatterns) {
        if (rule.regex.test(content)) {
          violations.push(`${rel}: matched forbidden rule [${rule.label}]`);
        }
      }
    }

    expect(violations).toEqual([]);
  });
});
