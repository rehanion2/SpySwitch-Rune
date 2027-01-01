#!/usr/bin/env node
// Prunes regenerable build caches under the workspace while preserving source, release
// credentials/caches under `_build/publish_*.json`, the root `SpySwitch.exe`, and the live
// `target/release-thin` executable.
//
// Usage:
//   node scripts/spyswitch/clean-workspace.mjs [--dry-run]

import { existsSync, lstatSync, readdirSync, rmSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "../..");
const dryRun = process.argv.includes("--dry-run");

const TARGETS = [
  "_build/target-spyswitch-release",
  "_build/ghostty-vt-local-cache",
  "_build/ghostty-vt-cache",
  "_build/ghostty-vt-out",
  "_build/ghostty-src",
  "_build/zig-cache-probe",
  "_build/zig-hello",
  "_build/zig-fetch-test",
  "_build/release-repo",
  "_build/test-update",
  "_build/spyswitch-release",
  "_build/__pycache__",
  "_build/libghostty-vt-source.tar.gz",
  "spyswitch-rust/packages/desktop/target/debug",
];

function dirSize(target) {
  const st = lstatSync(target);
  if (!st.isDirectory()) return st.size;
  let total = 0;
  for (const entry of readdirSync(target, { withFileTypes: true })) {
    const child = path.join(target, entry.name);
    if (entry.isSymbolicLink()) continue;
    total += entry.isDirectory() ? dirSize(child) : statSync(child).size;
  }
  return total;
}

function safeTarget(rel) {
  const abs = path.resolve(root, rel);
  const relCheck = path.relative(root, abs);
  if (relCheck.startsWith("..") || path.isAbsolute(relCheck)) return null;
  if (relCheck === "SpySwitch.exe" || relCheck.startsWith("spyswitch-rust/packages/desktop/target/release-thin")) return null;
  return abs;
}

let freed = 0;
let removed = 0;
for (const rel of TARGETS) {
  const abs = safeTarget(rel);
  if (!abs || !existsSync(abs)) continue;
  let size = 0;
  try {
    size = dirSize(abs);
  } catch {
    size = 0;
  }
  freed += size;
  if (dryRun) {
    console.log(`would remove ${rel} (${(size / 1048576).toFixed(1)} MB)`);
    continue;
  }
  try {
    rmSync(abs, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 });
    removed++;
    console.log(`removed ${rel} (${(size / 1048576).toFixed(1)} MB)`);
  } catch (err) {
    console.error(`failed ${rel}: ${err.message}`);
    process.exitCode = 1;
  }
}
console.log(`${dryRun ? "reclaimable" : "freed"} ${(freed / 1048576).toFixed(1)} MB${dryRun ? "" : ` across ${removed} target(s)`}`);
