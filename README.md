<p align="center">
  <img src="docs/images/banner.png" alt="SpySwitch — local-first multi-agent desktop console for OpenCode" width="100%">
</p>

<p align="center">
  <b>SpySwitch</b> is a local-first, Rust-native desktop console for OpenCode — branded with the SpySwitch emblem, extended with Spyhop continuation, plugin panels, and voice/scheduling tools.
</p>

<p align="center">
  <b>Rust · Rune · Spyhop auto-continue · Plugin panels</b>
</p>

---

## Quick start

Run the latest single-file Windows build directly from the workspace root:

```powershell
.\SpySwitch.exe
```

`SpySwitch.exe` is the signed-off `v2.7.0` one-file build (GUI subsystem, no console window), with Spyhop, Task List, Later, Voice, and Discord plugins embedded.

---

## Highlights

- **Rust-native desktop app** — built on [OpenCode (Rune)](https://github.com/anomalyco/opencode) with the SpySwitch app id, purple emblem across app icons, window/taskbar/EXE, and the free-limit banner suppressed.
- **Spyhop panel** — usage totals, running sessions, and recent main-session history in a side panel, plus an **Agents** titlebar button and Settings status page.
- **Task list plugin** — shows the session's latest `todowrite` checklist in a numbered side panel, auto-opens once per session, and reads through a bounded host MRU cache (16 sessions / 256 KiB) with cold-history fallback — zero `/message` fetches.
- **Shared Spyhop exit pool** — bundled `spyhop-session-exits.ts` server plugin routes sessions through a bounded exit pool (default `SPYHOP_EXITS_POOL_SIZE=1`, one wireproxy instead of one per historical session), keeps sub-agents on their root session's slot, rotates that slot on `429 FreeUsageLimitError`, and releases stale legacy `session:*` exits on load (`SPYHOP_EXITS_STALE_MINUTES`, default 10).
- **Keep-`continue` guard fix** — patched Spyhop 2.1.11 `zen_guard.py` with an independent retry lane (every 60s) that re-sends `continue` when per-session exits fail or no fresh IP is available, including compatibility with older deployed script signatures.
- **Voice & Later plugins** — per-session mic pill for editable local voice drafts; slash commands for delayed, scheduled, and recurring prompts.
- **Discord plugin** — connect Discord bots with tokens stored only in the OS keyring, export a session to a permanently locked set of Discord channels (public, or private with `@everyone` hidden), and mirror user and completed assistant messages to the primary channel. Supports multiple bots, extra per-agent/director/bot channels, chunked messages, and retryable partial exports. Open from the command palette (**Open Discord**), `/discord`, or **Settings › Discord**.

## Screenshots

<p align="center">
  <img src="docs/images/app-main.png" alt="SpySwitch new-session screen" width="100%">
</p>

<p align="center">
  <img src="docs/images/spyhop-panel.png" alt="Spyhop panel — usage and running sessions" width="360">
  &nbsp;&nbsp;
  <img src="docs/images/task-list-panel.png" alt="Task list panel" width="360">
</p>

## Project layout

| Path | Contents |
| --- | --- |
| `SpySwitch.exe` | Latest one-file Windows build (`v2.7.0`, 185 MB) — double-click to launch, no terminal window. |
| `spyswitch-rust/` | Full Rust desktop source (OpenCode Rune base + SpySwitch changes): `packages/desktop/plugins/{spyhop,task-list,later,voice,discord}`, bounded todo host cache, SpySwitch icons/app id, bundled session-exits plugin. |
| `scripts/spyswitch/clean-workspace.mjs` | Prunes regenerable build caches (`_build/*` scratch dirs and `target/debug`) without touching source, `SpySwitch.exe`, or the live `target/release-thin` build. Run `node scripts/spyswitch/clean-workspace.mjs --dry-run` first. |
| `SPYHOP/work/spyhop-2.1.11-fix/` | Patched Spyhop 2.1.11 guard (`src/zen_guard.py`), regression tests, Windows launcher source, manifest, PyInstaller spec. |
| `config/opencode/plugins/spyhop-session-exits.ts` | Shared bounded-pool Spyhop exit routing plugin for the OpenCode server. |
| `docs/images/` | README banner, logo, and UI screenshots. |

## Build from source

Prerequisites: Rust `1.99.1` (pinned in `spyswitch-rust/packages/desktop/rust-toolchain.toml`), Zig for the Ghostty-VT terminal build, platform build tools, and Node.js 18+ for guardrails.

```powershell
cd spyswitch-rust\packages\desktop
$env:OPENCODE_RUNE_WINDOW_TITLE = 'spyswitch'
$env:OPENCODE_RUNE_BUILD_CHANNEL = 'stable'
$env:OPENCODE_RUNE_BUNDLE_ID = 'ai.spyswitch.desktop'
$env:OPENCODE_RUNE_URL_SCHEME = 'spyswitch'
$env:OPENCODE_RUNE_VERSION = '1.0.0'
cargo build --profile release-thin -p opencode-desktop --no-default-features --features knobs,embed-plugins
```

The app lands at `spyswitch-rust\packages\desktop\target\release-thin\opencode-desktop.exe`.

## Upstream updates

SpySwitch ships its own update feed, built from upstream OpenCode releases with the SpySwitch overlay baked in. The in-app updater checks `https://github.com/rehanion2/SpySwitch-Rune/releases/latest/download/latest.json` and installs full modded thin+DLL payloads (`opencode-desktop.exe` + `opencode-desktop.dll`) from GitHub Releases. Set `SPYSWITCH_UPDATE_FEED` to point a local or test build at another manifest; URLs ending in `.json` use the static schema-1 JSON feed.

Mods are stored separately from upstream source so each OpenCode release can be re-synced and rebuilt automatically:

| Path | Contents |
| --- | --- |
| `spyswitch-overlay/` | SpySwitch-modified and added files (91 files) plus `.base/` copies of mergeable text files for 3-way merging. |
| `scripts/spyswitch/overlay.json` | Base upstream commit/ref, modified/added file lists, binary/generated/record classifications, custom plugin IDs. |
| `scripts/spyswitch/sync-upstream.mjs` | Downloads an upstream ref, prunes to the local package shape, reapplies the overlay with `git merge-file`, rebuilds plugin records with fresh FNV-1a-64 hashes, regenerates plugin-spec artifacts, and aborts on real conflicts. |
| `scripts/spyswitch/build-update.mjs` | Builds the Windows thin+DLL payload via `apps/installer/scripts/package.ps1` and writes schema-1 `latest.json` (version, size, SHA-256, relative asset URL). |
| `scripts/spyswitch/vendor/ghostty-vt-static-win64-83fb95624b04.lib` | Checksum-pinned Ghostty-VT static archive used by the release build when the terminal crate still pins commit `83fb95624b04`; newer upstream commits fall back to the cold Zig build. |
| `.github/workflows/spyswitch-update.yml` | Runs every 6 hours and on manual dispatch; syncs the latest `anomalyco/opencode` release, builds it, and publishes a GitHub Release (`v<version>`) with `latest.json` and the `.tar.zst` payload. |

Run the pipeline locally:

```powershell
node scripts/spyswitch/sync-upstream.mjs --ref v2.7.0
node scripts/spyswitch/build-update.mjs --version 2.7.0 --out _build\spyswitch-release\v2.7.0
```

Mods reattach on every launch of an updated build: `shell_env.rs` rewrites the bundled `spyhop-session-exits.ts` server plugin into `<config>/plugins`, the 24 bundled plugins (including Spyhop, Task List, Later, Voice, and Discord) are embedded in the binary, and the SpySwitch app identity/settings store keys carry across updates. The updater skips publisher CN pinning for unsigned SpySwitch builds and relies on the manifest SHA-256.

### Linux (Debian XFCE, x86_64)

Everything Linux is in one folder: `linux/`.

- `spyswitch_1.0.0_amd64.deb` — install with `sudo apt install ./linux/spyswitch_1.0.0_amd64.deb`
- `SpySwitch-1.0.0-linux-x64.tar.gz` — extract anywhere and run `./install.sh` (installs under `/usr` with `sudo`), or run `SpySwitch/usr/bin/spyswitch` directly from the extracted folder

Both install `/usr/bin/spyswitch`, the bundled Linux `opencode-cli` sidecar under `/usr/share/spyswitch/`, the externalized UI locales under `/usr/share/spyswitch/i18n/`, hicolor icons, and `ai.spyswitch.desktop` (Applications menu → **SpySwitch**, startup class `ai.spyswitch.desktop`, URL scheme `spyswitch://`). Runtime dependencies are the standard XFCE X11 stack: `libc6 (>= 2.31)`, `libgcc-s1`, `libxcb1`, `libx11-6`, `libxkbcommon0`, `libxkbcommon-x11-0`, `libfontconfig1`, `libfreetype6`, `libglib2.0-0`, `libdbus-1-3`, `libegl1`, `libgles2`, `libvulkan1`, and `libasound2t64` (or `libasound2` on Debian 12). Wayland, EGL/GLES, Vulkan, ALSA/Pulse/DBus and xkbcommon are loaded at runtime via `dlopen`, so the binary has no build-time system library dependencies beyond libc/libgcc.

Build natively on Debian/Ubuntu (recommended path for Linux):

```bash
sudo apt install build-essential python3 nodejs curl ca-certificates git
# Rust 1.99.1 via rustup, plus Zig 0.17.0 on PATH (or let crates/terminal fetch it)
cd spyswitch-rust/packages/desktop
export OPENCODE_RUNE_WINDOW_TITLE=spyswitch
export OPENCODE_RUNE_BUILD_CHANNEL=stable
export OPENCODE_RUNE_BUNDLE_ID=ai.spyswitch.desktop
export OPENCODE_RUNE_URL_SCHEME=spyswitch
export OPENCODE_RUNE_VERSION=1.0.0
cargo build --profile release-thin -p opencode-desktop --no-default-features --features knobs,embed-plugins

mkdir -p /tmp/spyswitch-cli
node scripts/fetch-cli.mjs --target linux-x64 --dest /tmp/spyswitch-cli --channel stable
python3 ../../../linux/package-spyswitch-linux.py \
  --bin target/release-thin/opencode-desktop \
  --cli-dir /tmp/spyswitch-cli \
  --i18n-dir target/release-thin/i18n \
  --out ../../../linux
```

Cross-compiling from Windows with `cargo-zigbuild` and Zig 0.17.0 also works (`cargo zigbuild --target x86_64-unknown-linux-gnu.2.31 …`), with one caveat: Zig on Windows cannot create the `libghostty-vt.so` symlinks the Ghostty build installs, so build a static-only `libghostty-vt.a` (comment out `shared.install(b.getInstallStep())` in the Ghostty `build.zig`) and point `GHOSTTY_SOURCE_DIR` or `GHOSTTY_VT_LIB` at it. The `package-spyswitch-linux.py` packager is pure Python and runs on both hosts.

After editing built-in plugin JS/TOML/locales, refresh embedded plugin records and run guardrails from `packages/desktop`:

```powershell
node _build\update-record.js
node scripts/guardrails/run.mjs
```

Patched Spyhop guard tests (Python 3):

```powershell
cd SPYHOP\work\spyhop-2.1.11-fix
python test_keep_continue_fix.py
python test_stuck_poll_fix.py
python test_last_hop_fix.py
```

## Notes

- On Windows the app unwraps `opencode.cmd` PATH shims (such as Spyhop's lane wrapper) to the real npm `opencode.exe` when available, so the background service launches hidden without opening a console window.
- Closing the last window on Windows minimizes SpySwitch to the system tray (Open / Quit menu). Quitting from the tray or File › Quit stops the managed service and terminates only this app's spawned process tree — service/CLI roots and their descendants (bun, rust helpers, browser/pty children) — validated by PID and creation time, leaving unrelated OpenCode, Spyhop, or OS processes untouched.
- In-UI strings retain the upstream **OpenCode** name; **SpySwitch** is the outer product/branding name.
- Built on **OpenCode (Rune)** `a71447e` (MIT).
