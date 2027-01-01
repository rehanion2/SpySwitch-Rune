"""OpenCode v2 background-service wiring: config, live process environment, restart and verification.

Why this module exists
----------------------
OpenCode v2 keeps one background service shared by the CLI, the TUI and OpenCode Desktop. Every client
discovers it through ``$XDG_STATE_HOME/opencode/service.json`` and reuses it when it is healthy -- no
client checks which proxy (if any) the running service actually uses. Only ``opencode service start``
(and ``restart``) reads ``$XDG_CONFIG_HOME/opencode/service.json`` and applies its ``env`` map; OpenCode
Desktop spawns the service itself from its own ``process.env`` and never loads ``service.json``'s env.

So editing service.json is not enough: a service that was already running (spawned earlier by Desktop or
by a CLI before the config was written) keeps running without spyhop's proxy and every client keeps
using it. That is how the free-limit error keeps coming back on a PC where spyhop says it is wired.

This module therefore:
  * reads and validates service.json like OpenCode does, repairing corrupt/invalid files (with a backup)
    and writing atomically;
  * reads the *live* environment of the running service process (PEB on Windows x64, /proc on Linux) to
    verify -- not assume -- that it points at spyhop's proxy;
  * restarts the service with the CLI version that matches the running service or OpenCode Desktop,
    stopping stale processes (never the Desktop window itself) and freeing a stuck port;
  * exposes a snapshot for diagnostics/health and a preflight for automated 'continue'/probe runs.
"""
from __future__ import annotations

import base64
import contextlib
import ctypes
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import spyhop_common as common

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")
LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"
PROXY_KEY_NAMES = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "NO_PROXY", "no_proxy")
_PROXY_LOWER = frozenset(k.lower() for k in PROXY_KEY_NAMES)
_HTTP_LOWER = frozenset(("https_proxy", "http_proxy"))
_NO_PROXY_LOWER = frozenset(("no_proxy",))
_LOOPBACK_TOKENS = frozenset(("127.0.0.1", "localhost", "::1"))

# Tests override this to a temporary path; normally it lives beside spyhop's own state.
LOCK_FILE = common.DEST_DIR / "opencode_service.lock"
_LOG_FILE = common.DEST_DIR / "logs" / "opencode_service.log"

_START_TIMEOUT = 36.0
_STOP_TIMEOUT = 15.0
_HEALTH_WAIT = 8.0
_VERIFY_ATTEMPTS = 2


# ----------------------------------------------------------------------------------------------- helpers
def _append_log(message: str) -> None:
    try:
        common.append_log(_LOG_FILE, message)
    except Exception:
        pass


def _short(exc: object, limit: int = 160) -> str:
    text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    return text[:limit]


def _safe_proxy_value(key: str, value: str) -> str:
    """Redact credentials from a proxy URL before it appears in diagnostics or logs."""
    low = key.lower()
    if low in _NO_PROXY_LOWER:
        return str(value)[:200]
    try:
        parts = urllib.parse.urlsplit(str(value))
        if parts.scheme and parts.hostname:
            host = parts.hostname
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = f":{parts.port}" if parts.port else ""
            return f"{parts.scheme}://{host}{port}"
    except Exception:
        pass
    return "(set)"


def _local_opener() -> urllib.request.OpenerDirector:
    # Built once; loopback only, never via a system proxy and without loading the HTTPS cert store.
    global _OPENER
    try:
        return _OPENER
    except NameError:
        pass
    _OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return _OPENER


# ------------------------------------------------------------------------------------------ paths
def _xdg_dir(env_name: str, default_parts: tuple[str, ...]) -> Path:
    raw = os.environ.get(env_name, "").strip()
    if raw:
        try:
            p = Path(raw).expanduser()
            if p.is_absolute():
                return p
        except Exception:
            pass
    return Path.home().joinpath(*default_parts)


def config_dir() -> Path:
    return _xdg_dir("XDG_CONFIG_HOME", (".config",)) / "opencode"


def state_dir() -> Path:
    return _xdg_dir("XDG_STATE_HOME", (".local", "state")) / "opencode"


def config_path() -> Path:
    return config_dir() / "service.json"


def registration_path() -> Path:
    return state_dir() / "service.json"


def proxy_url_for(proxy_port: int | None = None) -> str:
    port = int(proxy_port or common.SERVICE_PROXY_PORT)
    return f"http://127.0.0.1:{port}"


def default_port() -> int:
    # OpenCode moves 0xC0DE to 0x70DE on Windows (keeps the low 12 bits, avoids Hyper-V/WinNAT ranges).
    return 0x70DE if IS_WINDOWS else 0xC0DE


def desired_proxy_env(proxy_port: int | None = None, enable: bool = True) -> dict[str, str]:
    if not enable:
        return {}
    proxy_url = proxy_url_for(proxy_port)
    env = {
        "HTTPS_PROXY": proxy_url,
        "HTTP_PROXY": proxy_url,
        "NO_PROXY": LOOPBACK_NO_PROXY,
    }
    if not IS_WINDOWS:
        # Windows environment names are case-insensitive and Node collapses variants; setting both there
        # just leaves stale lowercase values in service.json that nobody reads and confuse checks.
        env["https_proxy"] = proxy_url
        env["http_proxy"] = proxy_url
        env["no_proxy"] = LOOPBACK_NO_PROXY
    return env


# ------------------------------------------------------------------------------------------ config file
def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_port(value: object) -> int | None:
    if _is_int(value) and 1 <= int(value) <= 65535:
        return int(value)
    if isinstance(value, float) and value.is_integer() and 1 <= int(value) <= 65535:
        return int(value)
    return None


def _url_port(url: str | None) -> int | None:
    if not url:
        return None
    try:
        p = urllib.parse.urlsplit(str(url)).port
        return int(p) if p and 1 <= int(p) <= 65535 else None
    except Exception:
        return None


def _target_service_port(cfg_obj: dict | None) -> int:
    """Port OpenCode will serve on with this config: configured port, else OpenCode's default."""
    if isinstance(cfg_obj, dict):
        p = _valid_port(cfg_obj.get("port"))
        if p:
            return p
    return default_port()


def _service_ports(reg: dict | None, cfg_obj: dict | None) -> list[int]:
    """Candidate OpenCode service ports for this XDG home: registered (running) port first, then target port."""
    ports: list[int] = []
    if reg:
        p = _url_port(reg.get("url"))
        if p and p not in ports:
            ports.append(p)
    target = _target_service_port(cfg_obj)
    if target not in ports:
        ports.append(target)
    return ports


def _sanitize_config(obj: object) -> tuple[dict, list[str]]:
    """Return a config that passes OpenCode's schema, plus human notes for every repair."""
    repairs: list[str] = []
    if not isinstance(obj, dict):
        return {}, ["service.json wasn't a JSON object"]
    cfg = dict(obj)
    if "disabled" in cfg and not isinstance(cfg["disabled"], bool):
        cfg.pop("disabled")
        repairs.append("removed invalid 'disabled'")
    if "remote" in cfg:
        rem = cfg["remote"]
        if isinstance(rem, bool):
            pass  # legacy shape; OpenCode itself migrates it when it reads the file
        elif not (isinstance(rem, dict) and isinstance(rem.get("route"), str)):
            cfg.pop("remote")
            repairs.append("removed invalid 'remote'")
    if "remoteAccepted" in cfg and cfg.get("remoteAccepted") is not True:
        cfg.pop("remoteAccepted")
        repairs.append("removed invalid 'remoteAccepted'")
    if "hostname" in cfg and not isinstance(cfg["hostname"], str):
        cfg.pop("hostname")
        repairs.append("removed invalid 'hostname'")
    if "port" in cfg:
        port = _valid_port(cfg["port"])
        if port is not None:
            if not _is_int(cfg["port"]):
                cfg["port"] = port
        else:
            raw_port = cfg["port"]
            fixed = None
            if isinstance(raw_port, str) and raw_port.strip().isdigit():
                fixed = _valid_port(int(raw_port.strip()))
            if fixed is not None:
                cfg["port"] = fixed
                repairs.append("fixed 'port'")
            else:
                cfg.pop("port")
                repairs.append("removed invalid 'port'")
    if "password" in cfg and not isinstance(cfg["password"], str):
        cfg.pop("password")
        repairs.append("removed invalid 'password'")
    if "cors" in cfg:
        cors = cfg["cors"]
        if not isinstance(cors, list):
            cfg.pop("cors")
            repairs.append("removed invalid 'cors'")
        elif not all(isinstance(x, str) for x in cors):
            cfg["cors"] = [x for x in cors if isinstance(x, str)]
            repairs.append("removed invalid entries from 'cors'")
    if "env" in cfg:
        env_map = cfg["env"]
        if not isinstance(env_map, dict):
            cfg.pop("env")
            repairs.append("removed invalid 'env'")
        else:
            clean: dict[str, str] = {}
            changed = False
            for key, value in env_map.items():
                if not isinstance(key, str):
                    changed = True
                    continue
                if isinstance(value, str):
                    clean[key] = value
                elif isinstance(value, bool):
                    clean[key] = "true" if value else "false"
                    changed = True
                elif isinstance(value, (int, float)):
                    clean[key] = str(value)
                    changed = True
                else:
                    changed = True
            if changed:
                cfg["env"] = clean
                repairs.append("fixed 'env' values")
    return cfg, repairs


def _config_schema_issue(obj: object) -> str | None:
    """First schema problem OpenCode would reject, or None when the file is valid as-is."""
    if not isinstance(obj, dict):
        return "service.json must be a JSON object"
    if "disabled" in obj and not isinstance(obj["disabled"], bool):
        return "'disabled' must be true or false"
    if "remote" in obj:
        rem = obj["remote"]
        if not isinstance(rem, bool) and not (isinstance(rem, dict) and isinstance(rem.get("route"), str)):
            return "'remote' must be an object with a string 'route'"
    if "remoteAccepted" in obj and obj.get("remoteAccepted") is not True:
        return "'remoteAccepted' can only be true"
    if "hostname" in obj and not isinstance(obj["hostname"], str):
        return "'hostname' must be a string"
    if "port" in obj and _valid_port(obj["port"]) is None:
        return "'port' must be a whole number between 1 and 65535"
    if "password" in obj and not isinstance(obj["password"], str):
        return "'password' must be a string"
    if "cors" in obj:
        cors = obj["cors"]
        if not isinstance(cors, list) or not all(isinstance(x, str) for x in cors):
            return "'cors' must be a list of strings"
    if "env" in obj:
        env_map = obj["env"]
        if not isinstance(env_map, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in env_map.items()):
            return "'env' must map names to strings"
    return None


def _load_config_file() -> dict:
    """Read service.json without modifying it. Never returns secret field values."""
    path = config_path()
    info = {
        "path": str(path), "exists": False, "parse_ok": False, "valid": False,
        "issue": None, "obj": None, "raw": b"", "status": "missing",
    }
    if not path.is_file():
        return info
    info["exists"] = True
    try:
        raw = path.read_bytes()
    except OSError as exc:
        info["status"] = "unreadable"
        info["issue"] = f"couldn't read it: {_short(exc)}"
        return info
    info["raw"] = raw
    if not raw.strip():
        info["status"] = "empty"
        info["issue"] = "the file is empty"
        return info
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        info["status"] = "bad_json"
        info["issue"] = f"not valid JSON ({_short(exc, 80)})"
        return info
    info["parse_ok"] = True
    issue = _config_schema_issue(obj)
    if issue:
        info["status"] = "bad_schema"
        info["issue"] = issue
        if isinstance(obj, dict):
            info["obj"] = obj
        return info
    info["status"] = "ok"
    info["valid"] = True
    info["obj"] = obj
    return info


def _proxy_env_entries(env_map: object) -> list[tuple[str, str]]:
    """All proxy-related entries of an env map, keeping the original key casing."""
    if not isinstance(env_map, dict):
        return []
    out: list[tuple[str, str]] = []
    for key, value in env_map.items():
        if isinstance(key, str) and key.lower() in _PROXY_LOWER and isinstance(value, str):
            out.append((key, value))
    return out


def _norm_proxy_url(value: str) -> str:
    return str(value or "").strip().rstrip("/").lower()


def _env_dict_matches_enabled(env_map: object, proxy_port: int | None) -> tuple[bool, list[str]]:
    """Does a config/process env map carry exactly the wiring spyhop wants when enabled?"""
    entries = _proxy_env_entries(env_map)
    reasons: list[str] = []
    proxy_url = _norm_proxy_url(proxy_url_for(proxy_port))
    by_low: dict[str, list[tuple[str, str]]] = {}
    for key, value in entries:
        by_low.setdefault(key.lower(), []).append((key, value))
    for low, label in (("https_proxy", "HTTPS_PROXY"), ("http_proxy", "HTTP_PROXY")):
        found = by_low.get(low, [])
        if not found:
            reasons.append(f"{label} is not set")
        else:
            bad = [v for _, v in found if _norm_proxy_url(v) != proxy_url]
            if bad:
                reasons.append(f"{label} is {_safe_proxy_value(label, bad[0])}, not {proxy_url_for(proxy_port)}")
    no_proxy_vals = [v for _, v in by_low.get("no_proxy", [])]
    if not no_proxy_vals:
        reasons.append("NO_PROXY is not set")
    else:
        for value in no_proxy_vals:
            tokens = {t.strip().lower() for t in str(value).split(",") if t.strip()}
            if not _LOOPBACK_TOKENS.issubset(tokens):
                reasons.append("NO_PROXY doesn't cover 127.0.0.1, localhost and ::1")
                break
    return (not reasons), reasons


def env_map_has_spyhop_proxy(env_map: object, proxy_port: int | None) -> tuple[bool, list[str]]:
    """True when an env map points any HTTP(S) proxy variable at spyhop's local proxy."""
    if not isinstance(env_map, dict):
        return False, []
    needle = f"127.0.0.1:{int(proxy_port or common.SERVICE_PROXY_PORT)}"
    hits: list[str] = []
    for key, value in env_map.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        if key.lower() in _HTTP_LOWER and needle in value:
            hits.append(f"{key}={_safe_proxy_value(key, value)}")
    return bool(hits), hits


def _atomic_write(path: Path, text: str) -> None:
    """Write service.json atomically like OpenCode does (temp file + rename with retries)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    data = text.encode("utf-8")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        if not IS_WINDOWS:
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        last_exc: Exception | None = None
        for _ in range(20):
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                last_exc = exc
                time.sleep(0.01)
        raise last_exc or OSError("rename failed")
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _backup_config_bytes(raw: bytes, keep: int = 3) -> str | None:
    if not raw:
        return None
    base = config_path()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = base.with_name(f"{base.name}.spyhop-bak-{stamp}")
    if candidate.exists():
        candidate = base.with_name(f"{base.name}.spyhop-bak-{stamp}-{os.getpid()}")
    n = 0
    while candidate.exists() and n < 50:
        n += 1
        candidate = base.with_name(f"{base.name}.spyhop-bak-{stamp}-{os.getpid()}-{n}")
    try:
        candidate.parent.mkdir(parents=True, exist_ok=True)
        with open(candidate, "xb") as fh:
            fh.write(raw)
        if not IS_WINDOWS:
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass
        try:
            olds = sorted(base.parent.glob(f"{base.name}.spyhop-bak-*"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in olds[keep:]:
                old.unlink()
        except OSError:
            pass
        return str(candidate)
    except Exception:
        return None


def inspect_config(proxy_port: int | None = None, enable: bool = True) -> dict:
    """Read-only view of service.json (no secrets) for diagnostics and health checks."""
    loaded = _load_config_file()
    obj = loaded.get("obj")
    env_map = obj.get("env") if isinstance(obj, dict) else None
    proxy_env: dict[str, str] = {}
    other_env = 0
    if isinstance(env_map, dict):
        for key, value in env_map.items():
            if not isinstance(key, str):
                continue
            if key.lower() in _PROXY_LOWER:
                proxy_env[key] = _safe_proxy_value(key, str(value))
            else:
                other_env += 1
    _, repairs = _sanitize_config(obj) if loaded["parse_ok"] else ([], [])
    if enable:
        desired_ok, reasons = _env_dict_matches_enabled(env_map, proxy_port)
    else:
        hits, _ = env_map_has_spyhop_proxy(env_map, proxy_port)
        desired_ok, reasons = (not hits), (["service.json still points at spyhop's proxy"] if hits else [])
    port_value = None
    if isinstance(obj, dict):
        port_value = _valid_port(obj.get("port"))
    return {
        "path": str(config_path()),
        "exists": loaded["exists"],
        "status": loaded["status"],
        "valid": loaded["valid"],
        "issue": loaded["issue"],
        "repairs_needed": repairs if loaded["parse_ok"] else ([] if not loaded["exists"] else ["file needs to be rewritten"]),
        "proxy_env": proxy_env,
        "other_env_keys": other_env,
        "desired_ok": bool(desired_ok),
        "desired_reasons": reasons,
        "disabled": obj.get("disabled") if isinstance(obj, dict) and isinstance(obj.get("disabled"), bool) else None,
        "port": port_value,
        "has_password": bool(isinstance(obj, dict) and isinstance(obj.get("password"), str) and obj.get("password")),
        "has_remote": bool(isinstance(obj, dict) and obj.get("remote") is not None),
    }


def apply_config(enable: bool, proxy_port: int | None = None) -> dict:
    """Make service.json valid and carry (or no longer carry) spyhop's proxy env. Atomic + backup."""
    loaded = _load_config_file()
    path = config_path()
    repairs: list[str] = []
    backup: str | None = None
    if loaded["status"] == "ok":
        cfg, repairs = _sanitize_config(loaded["obj"])
    elif loaded["status"] == "missing":
        cfg = {}
    else:
        # Corrupt / schema-invalid: keep a copy of the user's bytes before replacing anything.
        backup = _backup_config_bytes(loaded.get("raw") or b"")
        if loaded["status"] == "bad_json":
            repairs.append("service.json wasn't valid JSON")
        elif loaded["status"] == "empty":
            repairs.append("service.json was empty")
        elif loaded["status"] == "bad_schema":
            repairs.append(f"service.json was invalid ({loaded['issue']})")
        elif loaded["status"] == "unreadable":
            return {"ok": False, "changed": False, "wrote": False, "repaired": [],
                    "backup": None, "error": loaded["issue"] or "couldn't read service.json",
                    "path": str(path)}
        if loaded["parse_ok"]:
            cfg, more = _sanitize_config(loaded["obj"])
            repairs.extend(more)
        else:
            cfg = {}
    orig_raw = loaded.get("raw") or b""
    existed = loaded["exists"]

    if enable:
        env_map = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        new_env = {k: v for k, v in env_map.items() if k.lower() not in _PROXY_LOWER}
        new_env.update(desired_proxy_env(proxy_port, True))
        cfg["env"] = new_env
    else:
        if isinstance(cfg.get("env"), dict):
            env_map = {k: v for k, v in cfg["env"].items() if k.lower() not in _PROXY_LOWER}
            if env_map:
                cfg["env"] = env_map
            else:
                cfg.pop("env", None)

    if not existed and not cfg and not enable:
        return {"ok": True, "changed": False, "wrote": False, "repaired": repairs, "backup": backup,
                "error": None, "path": str(path), "sanitized": cfg}

    text = json.dumps(cfg, indent=2) + "\n"
    new_raw = text.encode("utf-8")
    changed = (not existed) or (new_raw != orig_raw)
    wrote = False
    error = None
    if changed:
        try:
            # Back up any file we're about to repair (not a normal env update of an already-valid file).
            if existed and not loaded["valid"] and backup is None:
                backup = _backup_config_bytes(orig_raw)
            elif existed and repairs and backup is None:
                backup = _backup_config_bytes(orig_raw)
            _atomic_write(path, text)
            wrote = True
        except Exception as exc:
            error = f"couldn't write {path.name}: {_short(exc)}"
    return {
        "ok": error is None, "changed": changed, "wrote": wrote, "repaired": repairs,
        "backup": backup, "error": error, "path": str(path), "sanitized": cfg,
    }


# ------------------------------------------------------------------------------------ registration + health
def _valid_registration(obj: object) -> tuple[dict | None, str | None]:
    if not isinstance(obj, dict):
        return None, "registration isn't a JSON object"
    url = obj.get("url")
    pid = obj.get("pid")
    if not isinstance(url, str) or not url:
        return None, "registration has no url"
    if not _is_int(pid) or int(pid) <= 0:
        return None, "registration has no valid pid"
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return None, "registration url can't be parsed"
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None, "registration url isn't a local http address"
    reg = {
        "url": url, "pid": int(pid),
        "version": obj.get("version") if isinstance(obj.get("version"), str) else None,
        "password": obj.get("password") if isinstance(obj.get("password"), str) else None,
        "id": obj.get("id") if isinstance(obj.get("id"), str) else None,
    }
    return reg, None


def read_registration() -> tuple[dict | None, str]:
    """Return (registration, status). Status is 'ok', 'missing', 'bad_json' or 'invalid:<reason>'."""
    path = registration_path()
    if not path.is_file():
        return None, "missing"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"unreadable: {_short(exc)}"
    try:
        obj = json.loads(raw)
    except Exception:
        return None, "bad_json"
    reg, issue = _valid_registration(obj)
    if issue:
        return None, f"invalid: {issue}"
    return reg, "ok"


def registration_info() -> dict:
    path = registration_path()
    out = {"path": str(path), "exists": path.is_file(), "status": "missing", "valid": False,
           "url": None, "pid": None, "version": None, "has_password": False}
    if not out["exists"]:
        return out
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        out["status"] = "bad_json"
        out["issue"] = _short(exc, 80)
        return out
    if isinstance(obj, dict):
        out["url"] = obj.get("url") if isinstance(obj.get("url"), str) else None
        out["pid"] = obj.get("pid") if _is_int(obj.get("pid")) else None
        out["version"] = obj.get("version") if isinstance(obj.get("version"), str) else None
        out["has_password"] = isinstance(obj.get("password"), str) and bool(obj.get("password"))
    reg, issue = _valid_registration(obj)
    out["valid"] = reg is not None
    out["status"] = "ok" if reg else "invalid"
    if issue:
        out["issue"] = issue
    return out


def probe_service(reg: dict | None, timeout: float = 2.0) -> dict:
    """GET /api/info on the registered service, matching OpenCode's own compatibility checks."""
    base = {"healthy": False, "failed": False, "down": False, "status": None,
            "version": None, "pid": None, "error": None, "compatible": False}
    if not reg:
        return {**base, "down": True, "error": "no registration"}
    req_url = reg["url"].rstrip("/") + "/api/info"
    req = urllib.request.Request(req_url, headers={"Accept": "application/json"})
    if reg.get("password"):
        token = base64.b64encode(f"opencode:{reg['password']}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", "Basic " + token)
    status: int | None = None
    body = b""
    try:
        with _local_opener().open(req, timeout=max(0.2, float(timeout))) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read(65536)
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        try:
            body = exc.read(65536)
        except Exception:
            body = b""
    except Exception as exc:
        return {**base, "down": True, "error": _short(exc)}
    server: dict | None = None
    if body:
        try:
            parsed = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and isinstance(parsed.get("version"), str) and _is_int(parsed.get("pid")):
                server = parsed
        except Exception:
            server = None
    if status == 404:
        return {**base, "status": 404, "error": "health endpoint missing (old OpenCode protocol)"}
    if server is None:
        return {**base, "status": status, "error": f"HTTP {status}: unexpected health reply"}
    if int(server["pid"]) != int(reg["pid"]):
        return {**base, "status": status, "error": "health pid doesn't match registration"}
    if reg.get("version") and server["version"] != reg["version"]:
        return {**base, "status": status, "error": "health version doesn't match registration"}
    if status == 200:
        return {**base, "healthy": True, "compatible": True, "status": 200,
                "version": server["version"], "pid": int(server["pid"])}
    if status == 500:
        return {**base, "failed": True, "compatible": True, "status": 500,
                "version": server["version"], "pid": int(server["pid"]),
                "error": "background service reports failure (HTTP 500)"}
    return {**base, "status": status, "compatible": True, "version": server["version"],
            "pid": int(server["pid"]), "error": f"background service isn't ready (HTTP {status})"}


# ---------------------------------------------------------------------- live environment of a process
_PEB: dict = {}


def _windows_peb_env(pid: int) -> dict:
    if struct.calcsize("P") != 8:
        raise OSError("live environment check needs 64-bit Python on Windows")
    if not _PEB:
        import ctypes.wintypes as wt

        class PROCESS_BASIC_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("ExitStatus", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("AffinityMask", ctypes.c_void_p),
                ("BasePriority", ctypes.c_void_p),
                ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p),
            ]

        ntdll = ctypes.WinDLL("ntdll")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll.NtQueryInformationProcess.argtypes = [wt.HANDLE, wt.ULONG, ctypes.c_void_p, wt.ULONG,
                                                    ctypes.POINTER(wt.ULONG)]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long
        kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel32.OpenProcess.restype = wt.HANDLE
        kernel32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                               ctypes.POINTER(ctypes.c_size_t)]
        kernel32.ReadProcessMemory.restype = wt.BOOL
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CloseHandle.restype = wt.BOOL
        _PEB.update(ntdll=ntdll, kernel32=kernel32, wt=wt, pbi_cls=PROCESS_BASIC_INFORMATION)
    ntdll = _PEB["ntdll"]
    kernel32 = _PEB["kernel32"]
    wt = _PEB["wt"]
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if not handle:
        raise OSError(f"OpenProcess({pid}) failed: {ctypes.get_last_error()}")
    try:
        pbi = _PEB["pbi_cls"]()
        retlen = wt.ULONG()
        st = ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(retlen))
        if st != 0:
            raise OSError(f"NtQueryInformationProcess failed ({st:#x})")

        def rpm(addr: int, size: int) -> bytes:
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t()
            ok = kernel32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(got))
            if not ok:
                raise OSError(f"ReadProcessMemory failed at {addr:#x} ({ctypes.get_last_error()})")
            return buf.raw[:got.value]

        peb = int(pbi.PebBaseAddress or 0)
        params_ptr = struct.unpack("<Q", rpm(peb + 0x20, 8))[0]
        env_ptr = struct.unpack("<Q", rpm(params_ptr + 0x80, 8))[0]
        data = b""
        chunk = 4096
        while len(data) < 2 * 1024 * 1024:
            data += rpm(env_ptr + len(data), chunk)
            text = data.decode("utf-16-le", errors="ignore")
            if "\x00\x00" in text:
                break
        text = data.decode("utf-16-le", errors="replace")
        out: dict[str, str] = {}
        for entry in text.split("\x00"):
            if not entry:
                if out:
                    break
                continue
            if "=" not in entry:
                continue
            key, value = entry.split("=", 1)
            if not key or key.startswith("="):
                continue  # hidden per-drive entries such as "=C:=C:\\..."
            out[key] = value
        return out
    finally:
        kernel32.CloseHandle(handle)


def _linux_proc_env(pid: int) -> dict:
    raw = Path(f"/proc/{int(pid)}/environ").read_bytes()
    out: dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if not item or b"=" not in item:
            continue
        key, value = item.split(b"=", 1)
        try:
            out[key.decode("utf-8", errors="replace")] = value.decode("utf-8", errors="replace")
        except Exception:
            continue
    return out


def read_process_env_ex(pid: int) -> tuple[dict | None, str | None]:
    """Read a process's live environment block. Returns (env, error); env is None when unavailable."""
    if not _is_int(pid) or pid <= 0:
        return None, "invalid pid"
    try:
        if IS_WINDOWS:
            return _windows_peb_env(pid), None
        if IS_LINUX:
            return _linux_proc_env(pid), None
        return None, f"live environment check isn't supported on {sys.platform}"
    except Exception as exc:
        return None, _short(exc)


def read_process_env(pid: int) -> dict | None:
    return read_process_env_ex(pid)[0]


def proxy_env_of(env: dict | None) -> tuple[dict[str, str] | None, list[str]]:
    """Sanitized proxy-related entries of a live environment (no secret values)."""
    if env is None:
        return None, []
    out: dict[str, str] = {}
    for key, value in env.items():
        if isinstance(key, str) and key.lower() in _PROXY_LOWER:
            out[key] = _safe_proxy_value(key, str(value))
    return out, [k for k in env if isinstance(k, str) and k.lower() in _PROXY_LOWER]


def validate_live_env(env: dict | None, enable: bool, proxy_port: int | None = None) -> tuple[bool, list[str]]:
    """Does a running service's actual environment satisfy spyhop's desired wiring?"""
    if env is None:
        return False, ["couldn't read the running service's environment"]
    if enable:
        return _env_dict_matches_enabled(env, proxy_port)
    hits, labels = env_map_has_spyhop_proxy(env, proxy_port)
    if hits:
        return False, [f"still routed through spyhop ({label})" for label in labels]
    return True, []


# ------------------------------------------------------------------------------- process inspection
def _process_info(pid: int | None) -> dict:
    info = {"pid": pid, "alive": False, "name": "", "exe": "", "cmdline": [], "create_time": 0.0,
            "is_desktop_gui": False, "is_spyhop": False}
    if not _is_int(pid) or int(pid) <= 0:
        return info
    try:
        import psutil
        p = psutil.Process(int(pid))
        try:
            if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                return info
        except Exception:
            return info
        info["alive"] = True
        try:
            info["create_time"] = float(p.create_time() or 0.0)
        except Exception:
            pass
        try:
            info["name"] = p.name() or ""
        except Exception:
            pass
        try:
            info["exe"] = p.exe() or ""
        except Exception:
            pass
        try:
            info["cmdline"] = [str(a) for a in (p.cmdline() or [])]
        except Exception:
            info["cmdline"] = []
    except Exception:
        return info
    exe = info["exe"]
    name = info["name"].lower()
    info["is_spyhop"] = bool(exe and common.is_own_path(exe))
    try:
        info["is_desktop_gui"] = bool(
            (name == "opencode.exe" or "opencode" in name) and exe and common._is_desktop_exe(exe))
    except Exception:
        info["is_desktop_gui"] = False
    return info


def _looks_like_opencode(info: dict) -> bool:
    if not info.get("alive") or info.get("is_spyhop") or info.get("is_desktop_gui"):
        return False
    name = (info.get("name") or "").lower()
    exe_name = os.path.basename(info.get("exe") or "").lower()
    return "opencode" in name or "opencode" in exe_name


def _looks_like_service_process(info: dict) -> bool:
    """An OpenCode CLI/background-service process (never the Desktop window)."""
    if not _looks_like_opencode(info):
        return False
    cmd = [str(x).lower() for x in (info.get("cmdline") or [])]
    if cmd:
        joined = " ".join(cmd)
        if "serve" in joined and "--service" in joined:
            return True
        if "--service" in joined:
            return True
        return False
    # cmdline unavailable (access denied): fall back to binary name heuristics
    name = (info.get("name") or "").lower()
    return name == "opencode.exe" or "opencode-cli" in name or name == "opencode"


def _listening_pids(port: int) -> set[int]:
    pids: set[int] = set()
    try:
        import psutil
        for conn in psutil.net_connections(kind="tcp"):
            try:
                laddr = conn.laddr
                if laddr and int(laddr.port) == int(port) and conn.pid and conn.pid > 0:
                    if conn.status in (psutil.CONN_LISTEN, "LISTEN", "LISTENING", None):
                        pids.add(int(conn.pid))
            except Exception:
                continue
    except Exception:
        pass
    return pids


def _port_open(port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_dead(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        if not _process_info(pid)["alive"]:
            return True
        time.sleep(0.1)
    return not _process_info(pid)["alive"]


def _kill_pid(pid: int, wait: float = 2.0) -> bool:
    try:
        import psutil
        p = psutil.Process(int(pid))
        if not p.is_running():
            return True
        try:
            p.terminate()
        except Exception:
            pass
        if _wait_dead(pid, wait):
            return True
        try:
            p.kill()
        except Exception:
            pass
        return _wait_dead(pid, wait)
    except Exception:
        return not _process_info(pid)["alive"]


# --------------------------------------------------------------------------------------------- CLI pick
_CLI_CACHE: dict[str, dict] = {}
_DESKTOP_CACHE: dict = {"at": 0.0, "path": None}


def _find_desktop_cached() -> str | None:
    now = time.monotonic()
    if now - float(_DESKTOP_CACHE.get("at") or 0.0) < 60.0:
        return _DESKTOP_CACHE.get("path")
    path = None
    try:
        path = common.find_opencode_desktop()
    except Exception:
        path = None
    _DESKTOP_CACHE.update(at=now, path=path)
    return path


def _desktop_cli_paths(desktop_path: str | None) -> list[tuple[str, str]]:
    """[(cli path, source)] for OpenCode Desktop's bundled and staged CLI executables."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(p: Path, source: str) -> None:
        if not p.is_file():
            return
        key = str(p).lower() if IS_WINDOWS else str(p)
        if key in seen:
            return
        seen.add(key)
        out.append((str(p), source))

    exe_names = ("opencode-cli.exe",) if IS_WINDOWS else ("opencode-cli",)
    desktops: list[str] = []
    if desktop_path:
        desktops.append(desktop_path)
    try:
        import psutil
        for p in psutil.process_iter(["name", "exe"]):
            try:
                name = (p.info.get("name") or "").lower()
                exe = p.info.get("exe") or ""
                if exe and "opencode" in name and exe.lower().endswith((".exe", "")) and common._is_desktop_exe(exe):
                    if exe not in desktops:
                        desktops.append(exe)
            except Exception:
                continue
    except Exception:
        pass
    if not desktop_path and not desktops:
        found = _find_desktop_cached()
        if found:
            desktops.append(found)
    for desk in desktops:
        dp = Path(desk)
        if dp.name.lower() == "opencode" and dp.parent.name == "MacOS" and dp.parent.parent.name == "Contents":
            res_dir = dp.parent.parent / "Resources"
        else:
            res_dir = dp.parent / "resources"
        for name in exe_names:
            add(res_dir / name, "desktop bundled")
    staging_roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if IS_WINDOWS and appdata:
        staging_roots.append(Path(appdata) / "ai.opencode.desktop" / "cli")
    else:
        staging_roots.append(Path.home() / ".config" / "ai.opencode.desktop" / "cli")
    for root in staging_roots:
        if not root.is_dir():
            continue
        found_files: list[Path] = []
        for name in exe_names:
            found_files.extend(root.glob(f"*/{name}"))
        found_files.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0.0, reverse=True)
        for f in found_files:
            add(f, "desktop staged")
    return out


def _unwrap_cmd(path_str: str) -> str:
    """For npm's opencode.cmd shim, prefer the real opencode.exe it launches."""
    p = Path(path_str)
    if not IS_WINDOWS or p.suffix.lower() not in (".cmd", ".bat"):
        return path_str
    for rel in (
        Path("node_modules") / "@opencode" / "cli" / "bin" / "opencode.exe",
        Path("node_modules") / "opencode-ai" / "bin" / "opencode.exe",
        Path("node_modules") / "@opencode" / "cli" / "bin" / "opencode",
    ):
        cand = p.parent / rel
        if cand.is_file():
            return str(cand)
    return path_str


def _launch_command(path_str: str) -> list[str]:
    p = Path(path_str)
    if IS_WINDOWS and p.suffix.lower() in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/c", path_str]
    return [path_str]


def _parse_version(text: str) -> tuple[str | None, tuple[int, int, int] | None]:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)([0-9A-Za-z.+-]*)?", text or "")
    if not m:
        return None, None
    version = m.group(0).strip()
    return version, (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _sibling_version(path_str: str) -> tuple[str | None, tuple[int, int, int] | None]:
    p = Path(path_str)
    for name in ("opencode-cli.version", p.name + ".version"):
        vf = p.with_name(name)
        if vf.is_file():
            try:
                version, parsed = _parse_version(vf.read_text(encoding="utf-8", errors="replace").strip())
                if version:
                    return version, parsed
            except Exception:
                pass
    return None, None


def _probe_cli(path_str: str) -> dict:
    p = Path(path_str)
    info: dict = {"path": path_str, "command": _launch_command(path_str), "version": None,
                  "major": None, "supports_service": False, "error": None, "source": ""}
    try:
        st = p.stat()
    except OSError as exc:
        info["error"] = f"missing: {_short(exc, 60)}"
        return info
    version, parsed = _sibling_version(path_str)
    from_sibling = bool(version)
    if not version:
        cache = _CLI_CACHE.get(path_str)
        if cache and cache.get("mtime_ns") == st.st_mtime_ns and cache.get("size") == st.st_size:
            return dict(cache["info"])
        env = os.environ.copy()
        for k in list(env):
            if k.lower() in _PROXY_LOWER:
                env.pop(k, None)
        try:
            r = subprocess.run(info["command"] + ["--version"], capture_output=True, text=True, errors="replace",
                               timeout=10.0, creationflags=common.NO_WINDOW_FLAGS, stdin=subprocess.DEVNULL, env=env)
            out = f"{r.stdout or ''}\n{r.stderr or ''}"
            version, parsed = _parse_version(out)
            if r.returncode != 0 and not version:
                info["error"] = f"--version exited {r.returncode}: {_short(out, 80)}"
        except subprocess.TimeoutExpired:
            info["error"] = "--version timed out"
        except Exception as exc:
            info["error"] = _short(exc, 100)
    if version and parsed:
        info["version"] = version
        info["major"] = parsed[0]
        info["supports_service"] = parsed[0] >= 2
    elif not info["error"]:
        info["error"] = "couldn't read the version"
    if not from_sibling:
        _CLI_CACHE[path_str] = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "info": dict(info)}
    return info


def _extra_cli_candidates() -> list[tuple[str, str]]:
    """Other places a real OpenCode CLI can live (npm global, PATH, standard paths)."""
    out: list[tuple[str, str]] = []
    appdata = os.environ.get("APPDATA")
    if IS_WINDOWS and appdata:
        npm = Path(appdata) / "npm"
        out.append((str(npm / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"), "npm CLI"))
        out.append((str(npm / "opencode.cmd"), "npm CLI"))
    for name in ("opencode.exe", "opencode"):
        found = shutil.which(name)
        if found:
            out.append((found, "PATH"))
    for cand in getattr(common, "_OPENCODE_CANDIDATES", ()):
        out.append((str(cand), "opencode CLI"))
    return out


def choose_cli(service_exe: str | None = None, desktop_path: str | None = None) -> dict:
    """Pick the CLI to (re)start the service with.

    Preference: the exe that is already running the service (same version, no Desktop replacement),
    then OpenCode Desktop's bundled/staged CLI (newest v2, so the service version matches Desktop),
    then any real OpenCode v2 CLI found on the machine. A v1 CLI is only returned when nothing newer
    exists, so callers can tell the user that free models need OpenCode v2.
    """
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(raw: str | None, source: str) -> tuple[str, str] | None:
        if not raw:
            return None
        path_str = _unwrap_cmd(raw)
        key = path_str.lower() if IS_WINDOWS else path_str
        if key in seen:
            return None
        seen.add(key)
        item = (path_str, source)
        candidates.append(item)
        return item

    service_item = add(service_exe, "running service") if service_exe else None
    desktop_items: list[tuple[str, str]] = []
    for path_str, source in _desktop_cli_paths(desktop_path):
        item = add(path_str, source)
        if item:
            desktop_items.append(item)
    try:
        add(common.find_opencode_cli(), "opencode CLI")
    except Exception:
        pass
    for path_str, source in _extra_cli_candidates():
        add(path_str, source)

    checked: list[dict] = []
    best_old: dict | None = None
    best_old_key: tuple[int, int, int] | None = None
    chosen: dict | None = None

    def probe_item(item: tuple[str, str]) -> dict | None:
        nonlocal best_old, best_old_key
        path_str, source = item
        p = Path(path_str)
        try:
            if not p.is_file() or common.is_own_path(path_str) or common._is_desktop_exe(str(p)):
                return None
        except Exception:
            return None
        info = _probe_cli(path_str)
        info["source"] = source
        checked.append({"path": path_str, "source": source, "version": info.get("version"),
                        "supports_service": info.get("supports_service"), "error": info.get("error")})
        if info.get("supports_service"):
            return info
        if info.get("version"):
            parsed = _parse_version(info.get("version") or "")[1] or (0, 0, 0)
            if best_old is None or best_old_key is None or parsed > best_old_key:
                best_old, best_old_key = info, parsed
        return None

    # 1. The running service's own exe wins when it supports the v2 service.
    if service_item:
        chosen = probe_item(service_item)
    # 2. Desktop's bundled/staged CLI: newest v2 among them (a stale v1 copy must not hide a newer one).
    if chosen is None and desktop_items:
        best_desktop: dict | None = None
        best_desktop_key: tuple[int, int, int] | None = None
        for item in desktop_items:
            info = probe_item(item)
            if info:
                parsed = _parse_version(info.get("version") or "")[1] or (0, 0, 0)
                if best_desktop is None or best_desktop_key is None or parsed > best_desktop_key:
                    best_desktop, best_desktop_key = info, parsed
        chosen = best_desktop
    # 3. Any other CLI on the machine, in candidate order.
    if chosen is None:
        for item in candidates:
            if item == service_item or item in desktop_items:
                continue
            info = probe_item(item)
            if info:
                chosen = info
                break
    if chosen is None:
        chosen = best_old
    return {
        "chosen": chosen,
        "path": chosen.get("path") if chosen else None,
        "command": chosen.get("command") if chosen else None,
        "version": chosen.get("version") if chosen else None,
        "supports_service": bool(chosen and chosen.get("supports_service")),
        "old_v1": bool(chosen and chosen.get("version") and not chosen.get("supports_service")),
        "error": None if chosen else ("no OpenCode CLI found" if not checked else
                                      (checked[0].get("error") or "no usable OpenCode v2 CLI found")),
        "source": chosen.get("source") if chosen else None,
        "checked": checked[:12],
    }


# ---------------------------------------------------------------------------------------------- lock
def _pid_exists(pid: int) -> bool:
    try:
        import psutil
        return bool(psutil.pid_exists(int(pid)))
    except Exception:
        return False


def _acquire_lock(timeout: float = 45.0, stale_after: float = 150.0) -> Path | None:
    lock_path = Path(LOCK_FILE)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pid": os.getpid(), "at": time.time()}))
            return lock_path
        except FileExistsError:
            stale = False
            try:
                age = time.time() - lock_path.stat().st_mtime
                owner = 0
                try:
                    owner = int(json.loads(lock_path.read_text(encoding="utf-8")).get("pid") or 0)
                except Exception:
                    owner = 0
                if age > stale_after:
                    stale = True
                elif owner and owner != os.getpid() and not _pid_exists(owner):
                    stale = True
            except OSError:
                stale = True
            if stale:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                continue
            if time.time() >= deadline:
                return None
            time.sleep(0.15)
        except OSError:
            if time.time() >= deadline:
                return None
            time.sleep(0.15)


def _release_lock(lock_path: Path | None) -> None:
    if not lock_path:
        return
    try:
        if lock_path.exists():
            lock_path.unlink()
    except OSError:
        pass


# ------------------------------------------------------------------------------------- CLI subprocesses
def _service_cli_env(enable: bool, proxy_port: int | None) -> dict:
    """Environment for our own CLI subprocesses.

    For enabling, drop all proxy variables from the parent so the service's env comes from service.json
    only. For disabling, only drop variables that point at spyhop's own proxy, leaving any proxy the user
    configured system-wide alone.
    """
    env = os.environ.copy()
    port = int(proxy_port or common.SERVICE_PROXY_PORT)
    needle = f"127.0.0.1:{port}"
    want = _norm_proxy_url(proxy_url_for(port))
    for key in list(env):
        if key.lower() not in _PROXY_LOWER:
            continue
        if enable:
            env.pop(key, None)
        else:
            value = str(env.get(key) or "")
            if needle in value or _norm_proxy_url(value) == want:
                env.pop(key, None)
    return env


def _run_cli(command: list[str] | None, args: list[str], timeout: float, env: dict | None = None) -> dict:
    if not command:
        return {"rc": -1, "out": "", "err": "", "timeout": False, "error": "no OpenCode CLI"}
    try:
        r = subprocess.run(list(command) + list(args), capture_output=True, text=True, errors="replace",
                           timeout=timeout, creationflags=common.NO_WINDOW_FLAGS,
                           stdin=subprocess.DEVNULL, env=env)
        return {"rc": r.returncode, "out": (r.stdout or "").strip(), "err": (r.stderr or "").strip(),
                "timeout": False, "error": None}
    except subprocess.TimeoutExpired as exc:
        def _txt(value: object) -> str:
            if isinstance(value, bytes):
                return value.decode("utf-8", errors="replace").strip()
            return str(value or "").strip()
        return {"rc": -1, "out": _txt(exc.stdout), "err": _txt(exc.stderr), "timeout": True,
                "error": f"timed out after {int(timeout)}s"}
    except Exception as exc:
        return {"rc": -1, "out": "", "err": "", "timeout": False, "error": _short(exc)}


def _first_line(text: str, limit: int = 220) -> str:
    for line in str(text or "").replace("\r", "\n").split("\n"):
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def stop_service(command: list[str] | None, proxy_port: int, service_ports: list[int] | int,
                 reg: dict | None = None, timeout: float = _STOP_TIMEOUT) -> dict:
    """Stop the registered OpenCode service and any OpenCode service process left holding its port(s).

    ``proxy_port`` is Spyhop's local proxy (used only to decide which proxy variables to strip from the
    CLI's own environment); ``service_ports`` are OpenCode's service ports. Only processes that are
    recognisably OpenCode's background service are killed; a foreign program on the port is reported.
    """
    if reg is None:
        reg, _ = read_registration()
    if isinstance(service_ports, int):
        service_ports = [service_ports]
    old_pid = reg["pid"] if reg else None
    killed: list[int] = []
    foreign: list[dict] = []
    cli_result = None
    if command:
        cli_result = _run_cli(command, ["service", "stop"], timeout, env=_service_cli_env(False, proxy_port))
    if old_pid and not _wait_dead(old_pid, 3.0):
        info = _process_info(old_pid)
        if _looks_like_service_process(info):
            _kill_pid(old_pid, 2.0)
            killed.append(old_pid)
    seen: set[int] = set()
    for sport in service_ports:
        for pid in _listening_pids(sport):
            if pid == os.getpid() or pid in seen:
                continue
            seen.add(pid)
            info = _process_info(pid)
            if _looks_like_service_process(info):
                if _wait_dead(pid, 0.1):
                    continue
                _kill_pid(pid, 2.0)
                killed.append(pid)
            elif info["alive"]:
                foreign.append({"pid": pid, "name": info.get("name") or info.get("exe") or "unknown",
                                "port": int(sport)})
    # Remove a registration that points at a dead process so clients don't keep probing it.
    reg2, st2 = read_registration()
    if reg2 and not _process_info(reg2["pid"])["alive"]:
        try:
            registration_path().unlink()
        except OSError:
            pass
    return {"old_pid": old_pid, "killed": killed, "foreign": foreign, "cli": cli_result}


def _wait_healthy(timeout: float = _HEALTH_WAIT) -> tuple[dict | None, dict]:
    deadline = time.time() + max(0.0, float(timeout))
    last_reg: dict | None = None
    last_probe: dict = {"healthy": False, "error": "no registration yet"}
    while True:
        reg, _ = read_registration()
        if reg:
            probe = probe_service(reg, timeout=1.5)
            last_reg, last_probe = reg, probe
            if probe["healthy"]:
                return reg, probe
        if time.time() >= deadline:
            return last_reg, last_probe
        time.sleep(0.25)


def _start_service_once(command: list[str], enable: bool, port: int) -> dict:
    res = _run_cli(command, ["service", "start"], _START_TIMEOUT, env=_service_cli_env(enable, port))
    if res.get("timeout"):
        return {"ok": False, "error": "OpenCode took too long to start its background service",
                "cli": res, "port_in_use": False}
    reg, probe = _wait_healthy(_HEALTH_WAIT)
    if probe.get("healthy") and reg:
        return {"ok": True, "reg": reg, "probe": probe, "cli": res, "port_in_use": False}
    detail = _first_line(res.get("err") or res.get("out") or "")
    low = detail.lower()
    port_in_use = "already in use" in low or "eaddrinuse" in low or "address already in use" in low
    if res.get("rc") == 0 and not detail:
        detail = probe.get("error") or "the service didn't answer after starting"
    elif res.get("error"):
        detail = res["error"]
    if res.get("rc") not in (0, None) and not res.get("error"):
        detail = f"service start exited {res.get('rc')}: {detail}" if detail else f"service start exited {res.get('rc')}"
    return {"ok": False, "error": detail or "OpenCode couldn't start its background service",
            "cli": res, "port_in_use": port_in_use, "reg": reg, "probe": probe}


# ------------------------------------------------------------------------------------- runtime state
def _inspect_runtime(enable: bool, proxy_port: int, probe_timeout: float = 2.0) -> dict:
    reg, reg_status = read_registration()
    info = _process_info(reg["pid"]) if reg else _process_info(None)
    reg_alive = bool(reg and info["alive"] and _looks_like_service_process(info))
    probe = probe_service(reg, probe_timeout) if reg else {
        "healthy": False, "failed": False, "down": True, "status": None, "version": None, "pid": None,
        "error": "no registration", "compatible": False}
    running = bool(reg_alive or probe.get("healthy"))
    env: dict | None = None
    env_error: str | None = None
    if reg and (reg_alive or probe.get("healthy")):
        env, env_error = read_process_env_ex(reg["pid"])
    if env is not None:
        live_ok, live_reasons = validate_live_env(env, enable, proxy_port)
    else:
        live_ok = False
        if not running:
            live_reasons = ["service isn't running"]
        elif reg_alive:
            live_reasons = [f"couldn't read the running service's environment ({env_error or 'unavailable'})"]
        else:
            live_reasons = ["service isn't running"]
    live_proxy, _ = proxy_env_of(env)
    return {
        "reg": reg, "reg_status": reg_status, "info": info, "reg_alive": reg_alive,
        "probe": probe, "healthy": bool(probe.get("healthy")), "running": running,
        "env": env, "env_error": env_error, "live_proxy": live_proxy,
        "live_ok": bool(live_ok and running), "live_reasons": live_reasons,
    }


def _runtime_public(rt: dict, proxy_port: int, enable: bool, fallback_service_port: int | None = None) -> dict:
    reg = rt.get("reg") or {}
    info = rt.get("info") or {}
    probe = rt.get("probe") or {}
    service_port = _url_port(reg.get("url")) or fallback_service_port or default_port()
    return {
        "running": bool(rt["running"]),
        "healthy": bool(rt["healthy"]),
        "failed": bool(probe.get("failed")),
        "status": probe.get("status"),
        "error": probe.get("error"),
        "pid": reg.get("pid") if reg else None,
        "url": reg.get("url") if reg else None,
        "version": probe.get("version") or (reg.get("version") if reg else None),
        "registered_version": reg.get("version") if reg else None,
        "exe": info.get("exe") or "",
        "name": info.get("name") or "",
        "process_is_service": bool(rt["reg_alive"]),
        "live_env_readable": rt.get("env") is not None,
        "live_env_proxy": rt.get("live_proxy") or {},
        "live_env_ok": (None if (not rt["running"] or rt.get("env") is None) else bool(rt["live_ok"])),
        "live_env_reasons": list(rt.get("live_reasons") or []),
        "port": int(service_port),
        "proxy_port": int(proxy_port),
    }


def _cli_public(cli: dict | None) -> dict:
    if not cli:
        return {"path": None, "version": None, "supports_service": False, "old_v1": False,
                "source": None, "error": "no OpenCode CLI found", "checked": []}
    return {
        "path": cli.get("path"), "version": cli.get("version"),
        "supports_service": bool(cli.get("supports_service")), "old_v1": bool(cli.get("old_v1")),
        "source": cli.get("source"), "error": cli.get("error"), "checked": cli.get("checked") or [],
    }


def _result(ok: bool, enable: bool, port: int, action: str, *, wired: bool = False, verified: bool | None = None,
            running: bool | None = None, error: str | None = None, reasons: list[str] | None = None,
            config: dict | None = None, cli: dict | None = None, runtime: dict | None = None,
            attempts: int = 0, note: str | None = None, locked: bool = False, cli_supports: bool = False) -> dict:
    return {
        "ok": bool(ok), "wired": bool(wired), "verified": verified, "enabled": bool(enable),
        "action": action, "error": error, "reasons": list(reasons or []), "running": running,
        "attempts": attempts, "note": note, "locked": bool(locked), "proxy_url": proxy_url_for(port),
        "proxy_port": int(port), "config": config or {}, "cli": _cli_public(cli), "service": runtime or {},
        "cli_supports_service": bool(cli_supports),
    }


def _config_public(cfg: dict) -> dict:
    return {k: cfg.get(k) for k in ("ok", "changed", "wrote", "repaired", "backup", "error", "path")}


# ---------------------------------------------------------------------------------------- ensure_wired
def ensure_wired(enable: bool = True, proxy_port: int | None = None, start_if_stopped: bool = True,
                 reason: str = "", lock_timeout: float = 45.0) -> dict:
    """Apply service.json and make the running background service actually use (or stop using) spyhop.

    Honest by construction: success for enabling requires a healthy service whose live process environment
    points at spyhop's proxy. If that can't be achieved the result says ok=False with the measured reason.
    """
    port = int(proxy_port or common.SERVICE_PROXY_PORT)
    lock = _acquire_lock(lock_timeout)
    if not lock:
        return _result(False, enable, port, "failed", error="another OpenCode service update is in progress",
                       locked=True, verified=False)
    try:
        cfg = apply_config(enable, port)
        cfg_pub = _config_public(cfg)
        if not cfg.get("ok"):
            return _result(False, enable, port, "failed", error=cfg.get("error") or "couldn't update service.json",
                           config=cfg_pub, verified=False)
        rt = _inspect_runtime(enable, port)
        action_cfg = "config" if cfg.get("changed") else "none"
        svc_ports = _service_ports(rt["reg"], cfg.get("sanitized"))
        target_port = _target_service_port(cfg.get("sanitized"))

        if enable:
            if rt["running"] and rt["healthy"] and rt["live_ok"]:
                return _result(True, enable, port, action_cfg, wired=True, verified=True, running=True,
                               config=cfg_pub, attempts=0, runtime=_runtime_public(rt, port, enable, target_port))
            if not rt["running"] and not start_if_stopped:
                return _result(True, enable, port, action_cfg, wired=True, verified=None, running=False,
                               config=cfg_pub, runtime=_runtime_public(rt, port, enable, target_port),
                               note="background service isn't running; service.json is wired for its next start")
            service_exe = rt["info"].get("exe") if rt["reg_alive"] and rt["info"].get("exe") else None
            cli = choose_cli(service_exe=service_exe)
            if not cli.get("supports_service"):
                err = ("OpenCode 1.x doesn't have the v2 background service; free models need OpenCode v2"
                       if cli.get("old_v1") else (cli.get("error") or "OpenCode v2 CLI not found"))
                return _result(False, enable, port, "failed", error=err, config=cfg_pub, cli=cli,
                               runtime=_runtime_public(rt, port, enable, target_port), verified=False, reasons=rt["live_reasons"])
            errors: list[str] = []
            attempts = 0
            for attempt in range(1, _VERIFY_ATTEMPTS + 1):
                attempts = attempt
                stop = stop_service(cli["command"], port, svc_ports, rt["reg"])
                blocking = [f for f in stop["foreign"] if f["port"] == target_port]
                if blocking:
                    f = blocking[0]
                    errors.append(f"port {target_port} is used by {f['name'] or 'another program'} (PID {f['pid']})")
                    break
                start = _start_service_once(cli["command"], True, port)
                if not start["ok"]:
                    errors.append(start["error"] or "couldn't start the background service")
                    rt = _inspect_runtime(True, port)
                    if start.get("port_in_use"):
                        # Another OpenCode service may have grabbed the port between checks; retry cleans it.
                        continue
                    continue
                reg2, probe2 = start["reg"], start["probe"]
                env2, env_err = read_process_env_ex(reg2["pid"])
                live_ok2, reasons2 = validate_live_env(env2, True, port)
                if live_ok2:
                    action = "started" if not rt["running"] else "restarted"
                    rt = {"reg": reg2, "reg_status": "ok", "info": _process_info(reg2["pid"]), "reg_alive": True,
                          "probe": probe2, "healthy": True, "running": True, "env": env2, "env_error": env_err,
                          "live_proxy": proxy_env_of(env2)[0], "live_ok": True, "live_reasons": []}
                    if attempt > 1 or reason:
                        _append_log(f"ensure({reason or 'app'}): {action} service pid={reg2['pid']} "
                                    f"version={probe2.get('version')} url={reg2['url']} wired to {proxy_url_for(port)}")
                    return _result(True, enable, port, action, wired=True, verified=True, running=True,
                                   config=cfg_pub, cli=cli, runtime=_runtime_public(rt, port, enable, target_port),
                                   attempts=attempts)
                errors.append("service started but isn't using spyhop: " + "; ".join(reasons2))
                _append_log(f"ensure({reason or 'app'}): attempt {attempt} service pid={reg2['pid']} not wired: "
                            f"{'; '.join(reasons2)}")
                rt = _inspect_runtime(True, port)
            err = "; ".join(dict.fromkeys(e for e in errors if e))
            return _result(False, enable, port, "failed", wired=False, verified=False, running=rt["running"],
                           error=err or "couldn't verify the background service is using spyhop",
                           reasons=rt["live_reasons"], config=cfg_pub, cli=cli,
                           runtime=_runtime_public(rt, port, enable, target_port), attempts=attempts)

        # ---- disabling ----
        if not rt["running"]:
            if rt["reg"] and not rt["info"]["alive"]:
                try:
                    registration_path().unlink()
                except OSError:
                    pass
            return _result(True, enable, port, action_cfg, wired=True, verified=True, running=False,
                           config=cfg_pub, runtime=_runtime_public(rt, port, enable, target_port))
        env = rt.get("env")
        hit, _labels = env_map_has_spyhop_proxy(env, port) if env is not None else (False, [])
        if env is not None and not hit:
            return _result(True, enable, port, action_cfg, wired=True, verified=True, running=True,
                           config=cfg_pub, runtime=_runtime_public(rt, port, enable, target_port))
        if env is None and not cfg.get("changed"):
            # Config never held spyhop's proxy and we can't read the process env: report unverified, no restart.
            return _result(True, enable, port, action_cfg, wired=True, verified=False, running=True, config=cfg_pub,
                           runtime=_runtime_public(rt, port, enable, target_port),
                           note="couldn't read the running service's environment; service.json is clean")
        service_exe = rt["info"].get("exe") if rt["reg_alive"] and rt["info"].get("exe") else None
        cli = choose_cli(service_exe=service_exe)
        command = cli.get("command") if cli.get("supports_service") else None
        stop = stop_service(command, port, svc_ports, rt["reg"])
        if stop["foreign"]:
            # Our registered service is gone; something else owns the port now. Nothing of OpenCode's is wired.
            rt2 = _inspect_runtime(False, port)
            return _result(True, enable, port, "stopped", wired=True, verified=True, running=bool(rt2["running"]) and rt2["healthy"],
                           config=cfg_pub, cli=cli, runtime=_runtime_public(rt2, port, enable, target_port), note="service stopped")
        errors: list[str] = []
        attempts = 0
        if command:
            for attempt in range(1, _VERIFY_ATTEMPTS + 1):
                attempts = attempt
                if attempt > 1:
                    stop_service(command, port, svc_ports, None)
                start = _start_service_once(command, False, port)
                if not start["ok"]:
                    errors.append(start["error"] or "couldn't start the background service")
                    break
                reg2, probe2 = start["reg"], start["probe"]
                env2, env_err = read_process_env_ex(reg2["pid"])
                ok2, reasons2 = validate_live_env(env2, False, port)
                if ok2:
                    rt = {"reg": reg2, "reg_status": "ok", "info": _process_info(reg2["pid"]), "reg_alive": True,
                          "probe": probe2, "healthy": True, "running": True, "env": env2, "env_error": env_err,
                          "live_proxy": proxy_env_of(env2)[0], "live_ok": True, "live_reasons": []}
                    return _result(True, enable, port, "restarted", wired=True, verified=env2 is not None, running=True,
                                   config=cfg_pub, cli=cli, runtime=_runtime_public(rt, port, enable, target_port),
                                   attempts=attempts)
                errors.append("restarted service still goes through spyhop: " + "; ".join(reasons2))
                _append_log(f"ensure({reason or 'app'}): disable attempt {attempt} still proxied: {'; '.join(reasons2)}")
            rt2 = _inspect_runtime(False, port)
            if not rt2["running"]:
                note = "background service stopped" + ("; " + errors[0] if errors else "")
                return _result(True, enable, port, "stopped", wired=True, verified=True, running=False,
                               config=cfg_pub, cli=cli, runtime=_runtime_public(rt2, port, enable, target_port), note=note,
                               attempts=attempts)
            return _result(False, enable, port, "failed", wired=False, verified=False, running=True,
                           error="; ".join(errors) or "background service still uses spyhop",
                           config=cfg_pub, cli=cli, runtime=_runtime_public(rt2, port, enable, target_port), attempts=attempts)
        rt2 = _inspect_runtime(False, port)
        return _result(not rt2["running"], enable, port, "stopped" if not rt2["running"] else "failed",
                       wired=not rt2["running"], verified=True, running=rt2["running"],
                       error=None if not rt2["running"] else "OpenCode CLI is needed to restart the service cleanly",
                       config=cfg_pub, cli=cli, runtime=_runtime_public(rt2, port, enable, target_port))
    finally:
        _release_lock(lock)


# ------------------------------------------------------------------------------------------- preflight
def preflight(proxy_port: int | None = None, lock_timeout: float = 20.0) -> dict:
    """Safety gate for automated 'continue' / IP-test runs.

    Returns {'ok': bool, 'use_standalone': bool, ...}. When ok is True the caller may launch
    ``opencode run``; use_standalone=True means: pass --standalone so the CLI starts its own private
    server, which inherits the proxy environment auto_resume/ip_probe put on the CLI process instead of
    trusting the shared background service. With ok False nothing should be sent at all.
    """
    port = int(proxy_port or common.SERVICE_PROXY_PORT)
    if not _port_open(port, 0.4):
        return {"ok": False, "use_standalone": False, "wired": False, "running": None,
                "message": f"spyhop's local proxy (127.0.0.1:{port}) isn't listening"}
    res = ensure_wired(True, port, start_if_stopped=False, reason="preflight", lock_timeout=lock_timeout)
    if res.get("ok") and res.get("wired"):
        running = bool(res.get("running"))
        return {
            "ok": True, "use_standalone": not running, "wired": True, "running": running,
            "message": ("OpenCode's background service is using spyhop" if running
                        else "no background service running; using a private server through spyhop"),
        }
    cli = res.get("cli") or {}
    if not cli.get("supports_service"):
        return {"ok": False, "use_standalone": False, "wired": False, "running": res.get("running"),
                "message": res.get("error") or "OpenCode v2 CLI not found"}
    # Repair failed (locked, unreadable env, port race...): a private server is independent of the shared
    # service and still inherits the proxy variables set by auto_resume/ip_probe, so traffic goes through
    # spyhop's proxy (which fails closed for OpenCode hosts) instead of the home IP.
    return {
        "ok": True, "use_standalone": True, "wired": False, "running": res.get("running"),
        "message": ("background service couldn't be verified (" + (res.get("error") or "unknown")
                    + "); using a private server through spyhop"),
    }


# -------------------------------------------------------------------------------------------- snapshot
def snapshot(enable: bool = True, proxy_port: int | None = None, probe_timeout: float = 1.5,
             desktop_path: str | None = None) -> dict:
    """Read-only measured state for diagnostics, UI tags and health checks (never includes secrets)."""
    port = int(proxy_port or common.SERVICE_PROXY_PORT)
    cinfo = inspect_config(port, enable)
    rt = _inspect_runtime(enable, port, probe_timeout)
    if desktop_path is None:
        desktop_path = _find_desktop_cached()
    service_exe = rt["info"].get("exe") if rt["reg_alive"] and rt["info"].get("exe") else None
    cli = choose_cli(service_exe=service_exe, desktop_path=desktop_path)
    target_port = _valid_port(cinfo.get("port")) or default_port()
    service = _runtime_public(rt, port, enable, target_port)
    service_port = _url_port(service.get("url")) or target_port
    service["port"] = int(service_port)
    proxy_open = _port_open(port, 0.25)
    port_pids: list[dict] = []
    for pid in sorted(_listening_pids(service_port)):
        pinfo = _process_info(pid)
        port_pids.append({"pid": pid, "name": pinfo.get("name") or "",
                          "is_opencode_service": _looks_like_service_process(pinfo)})
    service["port_listening"] = _port_open(service_port, 0.25)
    service["port_pids"] = port_pids
    if enable:
        config_wired = bool(cinfo["valid"] and cinfo["desired_ok"])
        service_wired = (not rt["running"]) or (rt["healthy"] and rt["live_ok"])
    else:
        config_wired = bool(cinfo["desired_ok"])
        service_wired = not (rt["running"] and rt["env"] is not None and not rt["live_ok"])
    wired = config_wired and service_wired
    issues: list[str] = []
    status = cinfo["status"]
    if status == "bad_json":
        issues.append("config_bad_json")
    elif status == "empty":
        issues.append("config_empty")
    elif status == "bad_schema":
        issues.append("config_invalid")
    elif status == "unreadable":
        issues.append("config_unreadable")
    if enable and not cinfo["desired_ok"]:
        issues.append("config_not_wired")
    if not enable and not cinfo["desired_ok"]:
        issues.append("config_still_proxied")
    if rt["running"]:
        if not rt["healthy"]:
            issues.append("service_unhealthy")
        if rt["env"] is None:
            if rt["reg_alive"]:
                issues.append("service_env_unreadable")
        elif enable and not rt["live_ok"]:
            issues.append("service_not_wired")
        elif not enable and not rt["live_ok"]:
            issues.append("service_still_proxied")
    if cli.get("old_v1"):
        issues.append("opencode_v1")
    elif not cli.get("supports_service"):
        issues.append("cli_missing")
    if enable and any(not p["is_opencode_service"] for p in port_pids) and rt["running"]:
        # Another program holds the configured service port while OpenCode says it is running: worth showing.
        issues.append("service_port_busy")
    desktop_info: dict = {"installed": bool(desktop_path), "path": desktop_path or ""}
    if desktop_path:
        dclis: list[dict] = []
        for dpath, dsource in _desktop_cli_paths(desktop_path):
            di = _probe_cli(dpath)
            dclis.append({"source": dsource, "path": dpath, "version": di.get("version"),
                          "supports_service": bool(di.get("supports_service")), "error": di.get("error")})
        desktop_info["cli"] = dclis[:4]
    config_pub = {k: v for k, v in cinfo.items() if not k.startswith("_")}
    return {
        "enabled": bool(enable), "proxy_port": port, "proxy_url": proxy_url_for(port),
        "proxy_listening": proxy_open, "wired": bool(wired), "config_wired": bool(config_wired),
        "service_wired": bool(service_wired),
        "needs_repair": bool((not wired) if enable else (not service_wired)),
        "config": config_pub, "registration": registration_info(), "service": service,
        "cli": _cli_public(cli), "desktop": desktop_info,
        "issues": issues, "config_file": str(config_path()),
        "registration_file": str(registration_path()),
    }


# ------------------------------------------------------------------------------------------- watchdog
_WATCH: dict = {"next_try": 0.0, "failures": 0, "last_log": 0.0, "last_reason": ""}


def watchdog_tick(proxy_port: int | None = None, enable: bool = True, desktop_path: str | None = None) -> dict:
    """Periodic self-heal: verify the running service's live env and repair drift (no-op when healthy)."""
    port = int(proxy_port or common.SERVICE_PROXY_PORT)
    now = time.time()
    if enable and not _port_open(port, 0.3):
        return {"action": "skip", "reason": "proxy_not_listening"}
    if now < float(_WATCH.get("next_try") or 0.0):
        return {"action": "skip", "reason": "backoff"}
    cinfo = inspect_config(port, enable)
    rt = _inspect_runtime(enable, port, 1.5)
    config_ok = bool(cinfo["valid"] and cinfo["desired_ok"])
    if enable:
        service_ok = (not rt["running"]) or (rt["healthy"] and rt["live_ok"])
        if config_ok and service_ok:
            _WATCH.update(failures=0, next_try=0.0, last_reason="")
            return {"action": "none", "ok": True, "wired": True}
        if rt["running"] and not rt["healthy"] and registration_path().is_file():
            try:
                if time.time() - registration_path().stat().st_mtime < 6.0:
                    return {"action": "skip", "reason": "service_starting"}
            except OSError:
                pass
        start_if_stopped = False
    else:
        if not rt["running"]:
            if config_ok:
                _WATCH.update(failures=0, next_try=0.0, last_reason="")
                return {"action": "none", "ok": True, "wired": True}
        elif config_ok and rt["env"] is not None and rt["live_ok"]:
            _WATCH.update(failures=0, next_try=0.0, last_reason="")
            return {"action": "none", "ok": True, "wired": True}
        start_if_stopped = True
    res = ensure_wired(enable, port, start_if_stopped=start_if_stopped, reason="watchdog", lock_timeout=5.0)
    if res.get("ok") and res.get("wired"):
        _WATCH.update(failures=0, next_try=0.0, last_reason="")
        action = res.get("action") or "none"
        if action != "none":
            _append_log(f"watchdog: repaired OpenCode service (action={action}, running={res.get('running')}, "
                        f"verified={res.get('verified')})")
        return {"action": action, "ok": True, "wired": True, "result": res}
    if res.get("locked"):
        return {"action": "skip", "reason": "locked"}
    failures = int(_WATCH.get("failures") or 0) + 1
    delay = min(180.0, 20.0 * (2 ** min(failures - 1, 4)))
    _WATCH.update(failures=failures, next_try=time.time() + delay, last_reason=res.get("error") or "")
    if time.time() - float(_WATCH.get("last_log") or 0.0) > 120.0:
        _WATCH["last_log"] = time.time()
        _append_log(f"watchdog: couldn't wire OpenCode service: {res.get('error') or 'unknown'} "
                    f"(retrying in {int(delay)}s)")
    return {"action": "failed", "ok": False, "error": res.get("error"), "result": res}


# -------------------------------------------------------------------------------------------- selftest
def selftest() -> list[tuple[str, bool, str]]:
    """Offline checks used by spyhop --selftest. Runs in a temp XDG dir; never touches the real config."""
    import tempfile
    results: list[tuple[str, bool, str]] = []
    saved = {k: os.environ.get(k) for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME")}
    tmp = tempfile.mkdtemp(prefix="spyhop-ocsvc-")
    port = 59998

    def check(name: str, fn) -> None:
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, f"exception: {_short(exc)}"
        results.append((name, bool(ok), detail))

    try:
        os.environ["XDG_CONFIG_HOME"] = os.path.join(tmp, "config")
        os.environ["XDG_STATE_HOME"] = os.path.join(tmp, "state")
        p = config_path()

        def t_sanitize():
            clean, repairs = _sanitize_config({
                "port": "28894", "env": ["nope"], "password": 123, "remoteAccepted": False,
                "remote": {"route": "abc"}, "disabled": "yes", "keep": 1,
            })
            ok = (clean.get("port") == 28894 and "env" not in clean and "password" not in clean
                  and "remoteAccepted" not in clean and clean.get("remote") == {"route": "abc"}
                  and "disabled" not in clean and clean.get("keep") == 1 and len(repairs) >= 4)
            return ok, f"port={clean.get('port')} repairs={len(repairs)}"

        def t_valid_legacy():
            ok = (_config_schema_issue({"remote": True, "env": {"A": "b"}}) is None
                  and _config_schema_issue({"env": ["x"]}) is not None
                  and _config_schema_issue({"port": 70000}) is not None)
            return ok, "legacy remote accepted; bad env/port rejected"

        def t_enable_and_idempotent():
            r1 = apply_config(True, port)
            data = json.loads(p.read_text(encoding="utf-8"))
            env = data.get("env", {})
            r2 = apply_config(True, port)
            ok = (r1["ok"] and r1["wrote"] and r2["ok"] and not r2["changed"]
                  and _env_dict_matches_enabled(env, port)[0]
                  and env.get("HTTPS_PROXY") == f"http://127.0.0.1:{port}"
                  and data.get("password") is None)
            return ok, f"wrote={r1['wrote']} second_changed={r2['changed']}"

        def t_disable_case_variants():
            d = json.loads(p.read_text(encoding="utf-8"))
            d["password"] = "pw"
            d["env"] = {"HTTPS_PROXY": "x", "Http_Proxy": "x", "https_proxy": "x", "NO_PROXY": "x",
                        "no_proxy": "x", "HTTP_PROXY": "x", "KEEP_ME": "1"}
            p.write_text(json.dumps(d), encoding="utf-8")
            r = apply_config(False, port)
            after = json.loads(p.read_text(encoding="utf-8"))
            return (r["ok"] and after.get("env") == {"KEEP_ME": "1"} and after.get("password") == "pw"
                    and after.get("disabled") is None), f"env_after={sorted(after.get('env', {}))}"

        def t_disable_drops_empty_env():
            p.write_text(json.dumps({"env": {"HTTPS_PROXY": "x", "http_proxy": "y"}, "password": "pw"}),
                         encoding="utf-8")
            r = apply_config(False, port)
            after = json.loads(p.read_text(encoding="utf-8"))
            return r["ok"] and "env" not in after and after.get("password") == "pw", f"keys={sorted(after)}"

        def t_corrupt_backup():
            p.write_text("{not json!!", encoding="utf-8")
            r = apply_config(True, port)
            cfg = json.loads(p.read_text(encoding="utf-8"))
            backup_ok = bool(r.get("backup") and Path(r["backup"]).read_text(encoding="utf-8") == "{not json!!")
            return (r["ok"] and backup_ok and "env" in cfg and cfg["env"].get("HTTP_PROXY", "").endswith(str(port))), \
                f"backup={bool(r.get('backup'))}"

        def t_live_env_semantics():
            good = desired_proxy_env(port, True)
            ok_good, _ = validate_live_env(good, True, port)
            missing, _ = validate_live_env({"NO_PROXY": LOOPBACK_NO_PROXY}, True, port)
            wrong, _ = validate_live_env({**good, "HTTPS_PROXY": "http://127.0.0.1:1"}, True, port)
            unread, _ = validate_live_env(None, True, port)
            dwired, _ = validate_live_env({"HTTP_PROXY": proxy_url_for(port)}, False, port)
            dclean, _ = validate_live_env({"PATH": "x"}, False, port)
            ok = ok_good and not missing and not wrong and not unread and not dwired and dclean
            return ok, "good/missing/wrong/unreadable/disable checked"

        def t_versions():
            v, parsed = _parse_version("opencode v2.4.6")
            v1, parsed1 = _parse_version("opencode v1.2.3")
            return (v == "2.4.6" and parsed == (2, 4, 6) and v1 == "1.2.3" and parsed1[0] == 1), f"{v}/{v1}"

        def t_registration_validation():
            good, issue = _valid_registration({"url": "http://127.0.0.1:28894", "pid": 12, "version": "2.4.6"})
            bad_url, _ = _valid_registration({"url": "http://example.com:28894", "pid": 12})
            bad_pid, _ = _valid_registration({"url": "http://127.0.0.1:1", "pid": "x"})
            return good is not None and issue is None and bad_url is None and bad_pid is None, "local url + pid checked"

        for name, fn in (
            ("ocsvc: sanitize invalid service config", t_sanitize),
            ("ocsvc: OpenCode schema validation (legacy remote)", t_valid_legacy),
            ("ocsvc: enable wiring + atomic idempotent write", t_enable_and_idempotent),
            ("ocsvc: disable removes case-variant proxy keys", t_disable_case_variants),
            ("ocsvc: disable drops empty env", t_disable_drops_empty_env),
            ("ocsvc: corrupt service.json backed up + repaired", t_corrupt_backup),
            ("ocsvc: live env verification semantics", t_live_env_semantics),
            ("ocsvc: CLI version parsing (v1 vs v2)", t_versions),
            ("ocsvc: registration validation", t_registration_validation),
        ):
            check(name, fn)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(tmp, ignore_errors=True)
    return results
