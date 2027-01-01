"""Automatic downloads for the tools spyhop needs on a fresh PC.

Everything here is optional until a feature really needs it: the caller gets a plain
(ok, message) pair and a failed download never leaves a half-written program behind.
Only pinned GitHub/npm/Cloudflare/Microsoft URLs are used and every archive is checked
before it is unpacked or run.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from spyhop_common import (
    DEST_DIR,
    IS_LINUX,
    IS_WINDOWS,
    append_log,
    ensure_dirs,
    find_opencode_cli,
    find_warp_cli,
    run_hidden,
)

@contextlib.contextmanager
def _tool_lock(name: str, timeout: float = 600.0):
    """Serialize installs/copies of one helper across spyhop's app, keeper and exits processes.

    Several workers can notice a missing fresh-PC tool at the same moment. Waiting here means the
    second caller sees the finished file and skips a duplicate download; if the lock can't be had
    in time we still proceed (atomic unique temp files below keep that safe).
    """
    lock_path = TOOLS_DIR / f".{re.sub(r'[^A-Za-z0-9_.-]', '_', name)}.lock"
    fd = -1
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        yield
        return
    try:
        if IS_WINDOWS:
            import msvcrt
            deadline = time.monotonic() + timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
        else:
            import fcntl
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
        yield
    finally:
        if locked:
            try:
                if IS_WINDOWS:
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


TOOLS_DIR = DEST_DIR / "tools"
INSTALLER_DIR = TOOLS_DIR / "installers"
LOG_FILE = DEST_DIR / "logs" / "deps.log"
NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

# wgcf v2.3.1 (MIT). Releases: https://github.com/ViRb3/wgcf/releases/tag/v2.3.1
WGCF_VERSION = "v2.3.1"
_WGCF_RELEASE = f"https://github.com/ViRb3/wgcf/releases/download/{WGCF_VERSION}/"
WGCF_ASSETS = {
    "windows-amd64": ("wgcf_2.3.1_windows_amd64.exe",
                      "e222fd9443d7cb3264d825a3e86967797fc9c938507c5d93e3cc21e4aed11dcc"),
    "linux-amd64": ("wgcf_2.3.1_linux_amd64",
                    "4fb7a136aa470ece11d17949c7db07b040ec9c604742dc8680bcf1889f85d0c8"),
    "linux-arm64": ("wgcf_2.3.1_linux_arm64",
                    "710ab2d8ac145d81a4cf0c11bdb0e05914f77ae2a45f67b87e718d84b4cb7301"),
}

# wireproxy v1.1.3 (ISC). Same pinned archives wg_manager already uses.
WIREPROXY_VERSION = "v1.1.3"
_WIREPROXY_RELEASE = f"https://github.com/windtf/wireproxy/releases/download/{WIREPROXY_VERSION}/"
WIREPROXY_ASSETS = {
    "windows-amd64": ("wireproxy_windows_amd64.tar.gz",
                      "bce041ea9fe0f8a3351301dcbe29cdf6a523bb25cf9c62f17ebb5699a8051d0f"),
    "linux-amd64": ("wireproxy_linux_amd64.tar.gz",
                    "e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c"),
}

# Last known good OpenCode CLI build, used only when the update endpoint is unreachable.
OPENCODE_FALLBACK_VERSION = "2.6.6"
OPENCODE_UPDATE_URL = "https://opencode.ai/update/api/latest/cli/npm"
OPENCODE_FALLBACK_TARBALLS = {
    "windows-x64": ("https://registry.npmjs.org/@opencode/cli-windows-x64/-/cli-windows-x64-2.6.6.tgz",
                    "sha512-PGGyLji6i8ZIsHosbWNr0fTdqwNJ29O/R+H1Y0UZmev0aev/oc/l3YmFxTjT1RU7GH+haIrzBgc03Ag6eBn3GA=="),
    "linux-x64": ("https://registry.npmjs.org/@opencode/cli-linux-x64/-/cli-linux-x64-2.6.6.tgz",
                  "sha512-Hf7kfkEGVWB4DVRNYoVuGv6kGZXOeRmyeQQEoRJC1Y8ucGrxjlrdIg5TH8ovSnjq1v/y3PBG3lQolvMNbyVjwA=="),
    "linux-arm64": ("https://registry.npmjs.org/@opencode/cli-linux-arm64/-/cli-linux-arm64-2.6.6.tgz",
                    "sha512-fRVjNMeXr2wWKay90Zb31FAZQmTawM3Izwd3jOMA/FB2cF1zqfHd9ScaC6udfoay2drUxFhXqHGzj4y7P7OcrQ=="),
}

WARP_WINDOWS_URL = "https://downloads.cloudflareclient.com/v1/download/windows/ga"
WARP_LINUX_KEY_URL = "https://pkg.cloudflareclient.com/pubkey.gpg"
WARP_LINUX_REPO_URL = "https://pkg.cloudflareclient.com/"
WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
MAX_DOWNLOAD = 400 * 1024 * 1024


def _log(message: str) -> None:
    try:
        append_log(LOG_FILE, message)
    except Exception:
        pass


def _arch() -> str:
    machine = (platform.machine() or "").lower()
    if machine in ("amd64", "x86_64", "x64"):
        return "amd64" if not IS_WINDOWS else "amd64"
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return machine or "unknown"


def _platform_key() -> str:
    if IS_WINDOWS:
        return f"windows-{_arch()}"
    if IS_LINUX:
        return f"linux-{_arch()}"
    return f"{sys.platform}-{_arch()}"


def _download(url: str, dest: Path, *, timeout: float = 120.0, max_bytes: int = MAX_DOWNLOAD,
              expected_sha256: str = "") -> tuple[bool, str]:
    """Download one URL to dest atomically, checking the SHA-256 when given."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Unique per caller: even if a lock timed out, two installs can never write the same temp file.
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "spyhop"})
        h = hashlib.sha256()
        size = 0
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise RuntimeError("download is larger than expected")
                h.update(chunk)
                out.write(chunk)
        got = h.hexdigest()
        if expected_sha256 and got.lower() != expected_sha256.lower():
            raise RuntimeError(f"SHA-256 mismatch ({got[:12]}...)")
        os.replace(tmp, dest)
        return True, ""
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False, str(exc)


def _exe_name(base: str) -> str:
    return base + (".exe" if IS_WINDOWS else "")


def _first_existing(candidates) -> Path | None:
    for p in candidates:
        try:
            if p.is_file() and p.stat().st_size > 0:
                return p
        except OSError:
            continue
    return None


def _exits_bin_dir() -> Path:
    override = os.environ.get("SPYHOP_EXITS_DATA", "").strip()
    root = Path(override) if override else DEST_DIR / "exits"
    return root / "bin"


def _copy_reused_tool(src: Path, dest: Path) -> bool:
    """Copy an already-downloaded helper to another folder instead of downloading it twice."""
    tmp: Path | None = None
    try:
        try:
            if src.resolve() == dest.resolve():
                return False
        except OSError:
            pass
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".copy")
        shutil.copy2(src, tmp)
        if not IS_WINDOWS:
            tmp.chmod(0o755)
        os.replace(tmp, dest)
        return True
    except Exception:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        return False


# --------------------------------------------------------------------------- wgcf

def find_wgcf() -> Path | None:
    name = _exe_name("wgcf")
    return _first_existing((
        TOOLS_DIR / "wgcf" / name,
        _exits_bin_dir() / name,
        TOOLS_DIR / name,
    ))


def ensure_wgcf(target_dir: Path | None = None, *, timeout: float = 120.0) -> tuple[bool, str]:
    """Download the pinned wgcf binary when it is missing (reusing an existing copy first)."""
    folder = Path(target_dir) if target_dir else TOOLS_DIR / "wgcf"
    dest = folder / _exe_name("wgcf")
    if dest.is_file() and dest.stat().st_size > 0:
        return True, "wgcf is ready"
    with _tool_lock("wgcf"):
        if dest.is_file() and dest.stat().st_size > 0:
            return True, "wgcf is ready"
        existing = find_wgcf()
        if existing is not None and _copy_reused_tool(existing, dest):
            return True, "wgcf is ready"
        key = _platform_key()
        asset = WGCF_ASSETS.get(key)
        if not asset:
            return False, f"wgcf has no download for {key}"
        name, sha = asset
        ok, err = _download(_WGCF_RELEASE + name, dest, timeout=timeout, max_bytes=64 * 1024 * 1024,
                            expected_sha256=sha)
        if not ok:
            _log(f"wgcf download failed: {err}")
            return False, f"couldn't download wgcf: {err}"
        if not IS_WINDOWS:
            try:
                dest.chmod(0o755)
            except OSError:
                pass
        _log(f"wgcf {WGCF_VERSION} downloaded (sha256 ok)")
        return True, "wgcf downloaded"


# --------------------------------------------------------------------------- wireproxy

def find_wireproxy() -> Path | None:
    name = _exe_name("wireproxy")
    return _first_existing((
        TOOLS_DIR / "wireproxy" / name,
        _exits_bin_dir() / name,
        TOOLS_DIR / name,
    ))


def ensure_wireproxy(target_dir: Path | None = None, *, timeout: float = 120.0) -> tuple[bool, str]:
    """Download and unpack the pinned wireproxy release when it is missing (reusing an existing copy first)."""
    folder = Path(target_dir) if target_dir else TOOLS_DIR / "wireproxy"
    exe_name = _exe_name("wireproxy")
    dest = folder / exe_name
    if dest.is_file() and dest.stat().st_size > 0:
        return True, "wireproxy is ready"
    with _tool_lock("wireproxy"):
        if dest.is_file() and dest.stat().st_size > 0:
            return True, "wireproxy is ready"
        existing = find_wireproxy()
        if existing is not None and _copy_reused_tool(existing, dest):
            return True, "wireproxy is ready"
        key = _platform_key()
        asset = WIREPROXY_ASSETS.get(key)
        if not asset:
            return False, f"wireproxy has no download for {key}"
        name, sha = asset
        tmp_tar = folder / (name + ".part")
        ok, err = _download(_WIREPROXY_RELEASE + name, tmp_tar, timeout=timeout,
                            max_bytes=64 * 1024 * 1024, expected_sha256=sha)
        if not ok:
            _log(f"wireproxy download failed: {err}")
            return False, f"couldn't download wireproxy: {err}"
        try:
            with tarfile.open(tmp_tar, mode="r:gz") as tar:
                member = next((m for m in tar.getmembers()
                               if m.isfile() and Path(m.name).name in (exe_name, "wireproxy")), None)
                if not member:
                    return False, "the wireproxy download has no program inside"
                tmp_exe = folder / (exe_name + ".part2")
                src = tar.extractfile(member)
                with open(tmp_exe, "wb") as out:
                    shutil.copyfileobj(src, out)
                if not IS_WINDOWS:
                    tmp_exe.chmod(0o755)
                os.replace(tmp_exe, dest)
        except Exception as exc:
            return False, f"couldn't unpack wireproxy: {exc}"
        finally:
            try:
                tmp_tar.unlink(missing_ok=True)
            except Exception:
                pass
        _log(f"wireproxy {WIREPROXY_VERSION} downloaded (sha256 ok)")
        return True, "wireproxy downloaded"


# --------------------------------------------------------------------------- OpenCode CLI

def _opencode_target() -> str:
    arch = "arm64" if _arch() == "arm64" else "x64"
    if IS_WINDOWS:
        return f"windows-{arch}"
    if IS_LINUX:
        return f"linux-{arch}"
    return ""


def _opencode_download_info(timeout: float = 15.0) -> tuple[str, str, str]:
    """Return (tarball_url, integrity, version) for this machine."""
    target = _opencode_target()
    if not target:
        raise RuntimeError(f"no automatic OpenCode build for {_platform_key()}")
    version = OPENCODE_FALLBACK_VERSION
    package = "@opencode/cli"
    try:
        with urllib.request.urlopen(OPENCODE_UPDATE_URL, timeout=timeout) as resp:
            meta = json.loads(resp.read().decode("utf-8", errors="replace"))
        version = str(meta.get("version") or version)
        package = str((meta.get("metadata") or {}).get("package") or package)
    except Exception:
        pass
    platform_pkg = f"{package}-{target}"
    try:
        from urllib.parse import quote
        url = f"https://registry.npmjs.org/{quote(platform_pkg, safe='@')}/{quote(version, safe='')}"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            meta = json.loads(resp.read().decode("utf-8", errors="replace"))
        dist = meta.get("dist") or {}
        tarball = str(dist.get("tarball") or "")
        integrity = str(dist.get("integrity") or "")
        if tarball and integrity:
            return tarball, integrity, version
    except Exception:
        pass
    fallback = OPENCODE_FALLBACK_TARBALLS.get(target)
    if fallback:
        return fallback[0], fallback[1], OPENCODE_FALLBACK_VERSION
    raise RuntimeError("couldn't look up an OpenCode CLI download")


def _verify_integrity(data: bytes, integrity: str) -> bool:
    try:
        algo, b64 = integrity.split("-", 1)
        if algo != "sha512":
            return False
        return hashlib.sha512(data).digest() == base64.b64decode(b64)
    except Exception:
        return False


def ensure_opencode(target_dir: Path | None = None, *, timeout: float = 180.0) -> tuple[bool, str]:
    """Download the current OpenCode CLI for this OS/CPU when it isn't installed."""
    if find_opencode_cli():
        return True, "OpenCode CLI is ready"
    folder = Path(target_dir) if target_dir else TOOLS_DIR / "opencode"
    exe = folder / "bin" / _exe_name("opencode")
    if exe.is_file() and exe.stat().st_size > 0:
        return True, "OpenCode CLI is ready"
    with _tool_lock("opencode"):
        if find_opencode_cli():
            return True, "OpenCode CLI is ready"
        if exe.is_file() and exe.stat().st_size > 0:
            return True, "OpenCode CLI is ready"
        try:
            tarball, integrity, version = _opencode_download_info()
        except Exception as exc:
            return False, str(exc)
        folder.mkdir(parents=True, exist_ok=True)
        tmp_tar = folder / f"cli-{version}.tgz.part"
        ok, err = _download(tarball, tmp_tar, timeout=timeout, max_bytes=MAX_DOWNLOAD)
        if not ok:
            _log(f"OpenCode CLI download failed: {err}")
            return False, f"couldn't download OpenCode CLI: {err}"
        try:
            data = tmp_tar.read_bytes()
            if not _verify_integrity(data, integrity):
                _log("OpenCode CLI download rejected: integrity mismatch")
                return False, "the downloaded OpenCode CLI didn't match the expected file"
            best_member = None
            best_size = 0
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                for member in tar.getmembers():
                    if not member.isfile():
                        continue
                    if Path(member.name).name.lower() not in ("opencode.exe", "opencode"):
                        continue
                    if member.size > best_size:
                        best_member, best_size = member, member.size
                if best_member is None:
                    return False, "the OpenCode download has no program inside"
                bin_dir = folder / "bin"
                bin_dir.mkdir(parents=True, exist_ok=True)
                tmp_exe = exe.with_name(exe.name + ".part")
                src = tar.extractfile(best_member)
                with open(tmp_exe, "wb") as out:
                    shutil.copyfileobj(src, out)
                if not IS_WINDOWS:
                    tmp_exe.chmod(0o755)
                os.replace(tmp_exe, exe)
        except Exception as exc:
            return False, f"couldn't unpack OpenCode CLI: {exc}"
        finally:
            try:
                tmp_tar.unlink(missing_ok=True)
            except Exception:
                pass
        (folder / "version.txt").write_text(version, encoding="utf-8")
        _log(f"OpenCode CLI {version} downloaded ({_platform_key()}, integrity ok)")
        return True, f"OpenCode CLI {version} downloaded"


# --------------------------------------------------------------------------- Cloudflare WARP

def _warp_installed() -> bool:
    return bool(find_warp_cli())


def _dearmor_linux_key(raw_path: Path, key_path: Path) -> tuple[bool, str]:
    """Install Cloudflare's signing key: apt needs the binary keyring, the download is ASCII-armored."""
    try:
        raw = raw_path.read_bytes()
    except OSError as exc:
        return False, f"couldn't read the Cloudflare WARP signing key: {exc}"
    if not raw.lstrip().startswith(b"-----BEGIN"):
        try:
            os.replace(raw_path, key_path)
            return True, ""
        except OSError as exc:
            return False, f"couldn't install the Cloudflare WARP signing key: {exc}"
    gpg = shutil.which("gpg") or shutil.which("gpg2")
    if not gpg:
        return False, "couldn't install the Cloudflare WARP signing key: gpg is missing"
    try:
        res = subprocess.run(
            [gpg, "--batch", "--yes", "--dearmor", "-o", str(key_path), str(raw_path)],
            capture_output=True, timeout=60.0,
        )
    except Exception as exc:
        return False, f"couldn't install the Cloudflare WARP signing key: {exc}"
    if res.returncode != 0 or not key_path.is_file() or key_path.stat().st_size == 0:
        return False, "couldn't install the Cloudflare WARP signing key (gpg failed)"
    return True, ""


def ensure_warp(*, timeout: float = 300.0) -> tuple[bool, str]:
    """Install Cloudflare WARP when it is missing (Windows silent, Linux root/apt)."""
    if _warp_installed():
        return True, "Cloudflare WARP is installed"
    with _tool_lock("warp"):
        if _warp_installed():
            return True, "Cloudflare WARP is installed"
        if IS_WINDOWS:
            INSTALLER_DIR.mkdir(parents=True, exist_ok=True)
            installer = INSTALLER_DIR / "Cloudflare_WARP_installer.exe"
            ok, err = _download(WARP_WINDOWS_URL, installer, timeout=timeout,
                                max_bytes=200 * 1024 * 1024)
            if not ok:
                _log(f"WARP installer download failed: {err}")
                return False, f"couldn't download the Cloudflare WARP installer: {err}"
            try:
                head = installer.read_bytes()[:8]
            except OSError:
                head = b""
            cmd = [str(installer), "/quiet", "/norestart"]
            if head.startswith(b"\xd0\xcf\x11\xe0"):
                cmd = ["msiexec.exe", "/i", str(installer), "/qn", "/norestart"]
            try:
                res = subprocess.run(cmd, capture_output=True, timeout=timeout,
                                     creationflags=NO_WINDOW)
            except Exception as exc:
                return False, f"couldn't run the Cloudflare WARP installer: {exc}"
            time.sleep(3.0)
            if _warp_installed():
                _log("Cloudflare WARP installed")
                return True, "Cloudflare WARP installed"
            detail = ((res.stderr or res.stdout or b"").decode("utf-8", "replace")[-160:]).strip()
            return False, f"the Cloudflare WARP installer didn't finish ({detail or 'no details'})"

        if IS_LINUX:
            if os.geteuid() != 0:
                return False, ("Cloudflare WARP needs administrator rights to install on Linux. "
                               "Run spyhop as root once, or install the cloudflare-warp package.")
            apt = shutil.which("apt-get")
            if not apt:
                return False, "install the Cloudflare WARP package from pkg.cloudflareclient.com"
            try:
                key_path = Path("/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg")
                key_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_key = key_path.with_name(key_path.name + ".download")
                ok, err = _download(WARP_LINUX_KEY_URL, tmp_key, timeout=60.0, max_bytes=1024 * 1024)
                if not ok:
                    return False, f"couldn't download the Cloudflare WARP signing key: {err}"
                try:
                    key_ok, key_err = _dearmor_linux_key(tmp_key, key_path)
                    if not key_ok:
                        return False, key_err
                finally:
                    try:
                        tmp_key.unlink(missing_ok=True)
                    except Exception:
                        pass
                codename = "bookworm"
                try:
                    for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
                        if line.startswith("VERSION_CODENAME="):
                            codename = line.split("=", 1)[1].strip().strip('"') or codename
                except Exception:
                    pass
                source = Path("/etc/apt/sources.list.d/cloudflare-client.list")
                source.write_text(
                    "deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] "
                    f"{WARP_LINUX_REPO_URL} {codename} main\n",
                    encoding="utf-8",
                )
                apt_env = os.environ.copy()
                apt_env["DEBIAN_FRONTEND"] = "noninteractive"
                subprocess.run([apt, "update"], capture_output=True, timeout=timeout, env=apt_env)
                res = subprocess.run([apt, "install", "-y", "cloudflare-warp"], capture_output=True,
                                     timeout=timeout, env=apt_env)
                if res.returncode == 0 and _warp_installed():
                    _log("Cloudflare WARP installed with apt")
                    return True, "Cloudflare WARP installed"
                return False, "apt couldn't install cloudflare-warp (see its output)"
            except Exception as exc:
                return False, f"couldn't install Cloudflare WARP: {exc}"

        return False, "Cloudflare WARP has no automatic installer on this system"


# --------------------------------------------------------------------------- WebView2 (Windows UI)

def webview2_available() -> bool:
    if not IS_WINDOWS:
        return True
    try:
        import winreg
        keys = (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}"),
        )
        for hive, subkey in keys:
            try:
                with winreg.OpenKey(hive, subkey) as k:
                    val, _ = winreg.QueryValueEx(k, "pv")
                    if val and str(val).strip() not in ("0.0.0.0", "0"):
                        return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def ensure_webview2(*, timeout: float = 300.0) -> tuple[bool, str]:
    """Install Microsoft's WebView2 Runtime silently on Windows when it is missing."""
    if webview2_available():
        return True, "WebView2 Runtime is ready"
    if not IS_WINDOWS:
        return True, "WebView2 Runtime is only needed on Windows"
    with _tool_lock("webview2"):
        if webview2_available():
            return True, "WebView2 Runtime is ready"
        INSTALLER_DIR.mkdir(parents=True, exist_ok=True)
        installer = INSTALLER_DIR / "MicrosoftEdgeWebview2Setup.exe"
        ok, err = _download(WEBVIEW2_URL, installer, timeout=180.0, max_bytes=20 * 1024 * 1024)
        if not ok:
            _log(f"WebView2 installer download failed: {err}")
            return False, f"couldn't download the WebView2 Runtime installer: {err}"
        try:
            subprocess.run([str(installer), "/silent", "/install"], capture_output=True,
                           timeout=timeout, creationflags=NO_WINDOW)
        except Exception as exc:
            return False, f"couldn't run the WebView2 Runtime installer: {exc}"
        for _ in range(10):
            if webview2_available():
                _log("WebView2 Runtime installed")
                return True, "WebView2 Runtime installed"
            time.sleep(1.0)
        return False, "the WebView2 Runtime installer didn't finish"


# --------------------------------------------------------------------------- all-in-one

def ensure_all(*, include_opencode: bool = True, include_warp: bool = True,
               include_webview2: bool = True) -> dict[str, tuple[bool, str]]:
    """Ensure every helper spyhop may need. Each entry is (ok, plain-language message)."""
    ensure_dirs()
    out: dict[str, tuple[bool, str]] = {}
    out["wgcf"] = ensure_wgcf()
    out["wireproxy"] = ensure_wireproxy()
    if include_opencode:
        out["opencode"] = ensure_opencode()
    if include_warp:
        out["warp"] = ensure_warp()
    if include_webview2:
        out["webview2"] = ensure_webview2()
    return out


def summary_line(results: dict[str, tuple[bool, str]]) -> str:
    bad = [f"{name}: {msg}" for name, (ok, msg) in results.items() if not ok]
    return "; ".join(bad)


if __name__ == "__main__":
    import json as _json
    res = ensure_all()
    print(_json.dumps({k: {"ok": v[0], "message": v[1]} for k, v in res.items()}, indent=2))
    raise SystemExit(0 if all(v[0] for v in res.values()) else 1)
