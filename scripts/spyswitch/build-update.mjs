#!/usr/bin/env node
// Builds the modded SpySwitch Windows thin+DLL release and emits the GitHub Releases
// `latest.json` manifest consumed by the in-app updater.
//
// Usage:
//   node scripts/spyswitch/build-update.mjs [--version <ver>] [--out <dir>] [--notes <text>]
//        [--no-package] [--pgo] [--cargo <cmd>]
//
// `--no-package` assumes the payload already exists in --out (useful for republishing/re-signing).

import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { createReadStream, existsSync, mkdirSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(here, "../..");
const overlayMetaPath = path.join(here, "overlay.json");

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith("--")) continue;
    const key = a.slice(2);
    if (["no-package", "pgo", "help"].includes(key)) out[key] = true;
    else {
      const val = argv[++i];
      if (val === undefined) throw new Error(`missing value for --${key}`);
      out[key] = val;
    }
  }
  return out;
}

function log(msg) {
  process.stdout.write(`build-update: ${msg}\n`);
}

function run(cmd, args, opts = {}) {
  const res = spawnSync(cmd, args, { stdio: "inherit", ...opts });
  if (res.error) throw res.error;
  if (res.status !== 0) throw new Error(`${cmd} ${args.join(" ")} failed (${res.status})`);
  return res;
}

function sha256File(file) {
  return new Promise((resolve, reject) => {
    const hash = createHash("sha256");
    const stream = createReadStream(file);
    stream.on("data", (chunk) => hash.update(chunk));
    stream.on("error", reject);
    stream.on("end", () => resolve(hash.digest("hex")));
  });
}

function sha256FileSync(file) {
  return createHash("sha256").update(readFileSync(file)).digest("hex");
}

// Links the vendored Ghostty VT archive only when it was built for the commit the
// terminal crate pins; a newer upstream commit falls back to the cold build path.
function vendoredGhosttyLib(desktopDir) {
  const support = path.join(desktopDir, "crates", "terminal", "build_support.rs");
  if (!existsSync(support)) return null;
  const match = readFileSync(support, "utf8").match(/GHOSTTY_COMMIT\s*:\s*&str\s*=\s*"([0-9a-f]{12,})"/);
  if (!match) return null;
  const lib = path.join(here, "vendor", `ghostty-vt-static-win64-${match[1].slice(0, 12)}.lib`);
  if (!existsSync(lib)) return null;
  const sumPath = `${lib}.sha256`;
  if (!existsSync(sumPath)) throw new Error(`missing checksum for vendored Ghostty archive: ${sumPath}`);
  const expected = readFileSync(sumPath, "utf8").trim().split(/\s+/)[0].toLowerCase();
  const actual = sha256FileSync(lib);
  if (actual !== expected) throw new Error(`vendored Ghostty archive checksum mismatch: ${lib}`);
  return lib;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) {
    console.log(
      "usage: node scripts/spyswitch/build-update.mjs [--version <ver>] [--out <dir>] [--notes <text>] [--no-package] [--pgo] [--cargo <cmd>]",
    );
    return;
  }
  const meta = existsSync(overlayMetaPath) ? JSON.parse(readFileSync(overlayMetaPath, "utf8")) : {};
  const version = args.version || meta.version || String(meta.baseRef || "").replace(/^v/, "");
  if (!/^\d+\.\d+\.\d+([-+].+)?$/.test(version || "")) {
    throw new Error(`invalid or missing release version: ${version ?? "(none)"}`);
  }
  const outDir = path.resolve(args.out || path.join(repoRoot, "_build", "spyswitch-release", `v${version}`));
  mkdirSync(outDir, { recursive: true });

  const desktopDir = path.join(repoRoot, "spyswitch-rust", "packages", "desktop");
  const packageScript = path.join(desktopDir, "apps", "installer", "scripts", "package.ps1");
  const stageName = `OpenCode-Rune-${version}-windows-x64`;
  const payloadName = `${stageName}.tar.zst`;
  const payloadPath = path.join(outDir, payloadName);

  if (!args["no-package"]) {
    if (!existsSync(packageScript)) throw new Error(`missing package script: ${packageScript}`);
    const env = { ...process.env };
    env.OPENCODE_RUNE_WINDOW_TITLE = "spyswitch";
    env.OPENCODE_RUNE_BUILD_CHANNEL = "stable";
    env.OPENCODE_RUNE_BUNDLE_ID = "ai.spyswitch.desktop";
    env.OPENCODE_RUNE_URL_SCHEME = "spyswitch";
    env.OPENCODE_RUNE_VERSION = version;
    // Drop build flags that would leak the host's own PGO/branch mode into a release build.
    delete env.GITHUB_HEAD_REF;
    if (!args.pgo) env.OPENCODE_NO_PGO = "1";
    if (!env.GHOSTTY_VT_LIB) {
      const vendoredGhostty = vendoredGhosttyLib(desktopDir);
      if (vendoredGhostty) {
        env.GHOSTTY_VT_LIB = vendoredGhostty;
        log(`using vendored Ghostty VT archive ${path.relative(repoRoot, vendoredGhostty)}`);
      }
    }
    const pkgArgs = [
      "-NoProfile",
      "-ExecutionPolicy",
      "Bypass",
      "-File",
      packageScript,
      "-Out",
      outDir,
      "-Profile",
      "release-thin",
      "-Arch",
      "x64",
      "-Cargo",
      args.cargo || "cargo",
      "-StageOnly",
    ];
    if (!args.pgo) pkgArgs.push("-NoPgo");
    let shellCmd = args.shell || (process.platform === "win32" ? "powershell" : "pwsh");
    if (!args.shell && process.platform === "win32" && spawnSync("pwsh", ["-NoProfile", "-Command", "exit 0"]).status === 0) {
      shellCmd = "pwsh";
    }
    log(`packaging SpySwitch (OpenCode ${version}) into ${outDir}`);
    run(shellCmd, pkgArgs, { cwd: desktopDir, env });

    const stageDir = path.join(outDir, "stage");
    if (!existsSync(stageDir)) throw new Error(`staged payload folder missing: ${stageDir}`);
    rmSync(payloadPath, { force: true });
    const entries = readdirSync(stageDir, { withFileTypes: true })
      .map((e) => e.name)
      .sort();
    const tarExe = process.env.SystemRoot
      ? path.join(process.env.SystemRoot, "System32", "tar.exe")
      : "tar";
    log(`compressing ${payloadName} (${entries.length} entries)`);
    run(tarExe, [
      "--format",
      "paxr",
      "--zstd",
      "--options",
      "zstd:compression-level=19,zstd:threads=0",
      "-cf",
      payloadPath,
      "-C",
      stageDir,
      "--",
      ...entries,
    ]);
  }

  if (!existsSync(payloadPath)) throw new Error(`payload missing after package: ${payloadPath}`);
  const size = statSync(payloadPath).size;
  if (!size) throw new Error(`payload is empty: ${payloadPath}`);
  const sha256 = await sha256File(payloadPath);
  const manifest = {
    schema: 1,
    app: "opencode",
    artifact: "desktop",
    channel: "stable",
    release: {
      version,
      rollout_percent: 100,
      required: false,
      notes:
        args.notes ||
        `SpySwitch modded build of OpenCode ${version}. Spyhop, plugin panels, exit pool, tray behavior, and bundled plugins are reattached by this build.`,
      targets: {
        "windows-x64-zst": {
          url: payloadName,
          size,
          sha256,
        },
      },
    },
  };
  const manifestPath = path.join(outDir, "latest.json");
  writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`);
  writeFileSync(
    path.join(outDir, "build.json"),
    `${JSON.stringify(
      {
        version,
        baseRef: meta.baseRef || null,
        baseCommit: meta.baseCommit || null,
        payload: payloadName,
        size,
        sha256,
        manifest: "latest.json",
      },
      null,
      2,
    )}\n`,
  );
  log(`payload ${payloadName} (${size} bytes, sha256 ${sha256})`);
  log(`manifest ${manifestPath}`);
}

main().catch((err) => {
  console.error(`build-update: ${err?.message || err}`);
  process.exit(1);
});
