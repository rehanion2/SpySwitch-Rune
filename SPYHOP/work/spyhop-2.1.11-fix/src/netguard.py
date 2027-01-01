"""spyhop network choke point.

Every urllib call made by spyhop passes through here. Only the hosts the app actually needs
are allowed: loopback, Cloudflare's endpoints used by WARP, the Tor download mirrors, the
optional local extras (GitHub/HuggingFace), and OpenCode's own site. Anything else fails
before a packet leaves the machine.

OpenCode's own traffic does not go through this module: it is proxied by zen_proxy over
raw sockets, which is the whole point of the app.
"""

from __future__ import annotations

import ipaddress
import urllib.error
import urllib.parse
import urllib.request

_ALLOWED_EXACT = {
    "api64.ipify.org",
    "one.one.one.one",
    "cloudflare.com",
    "dns.google",
    "archive.org",
    "tor.eff.org",
    "github.com",
    "huggingface.co",
    "hf.co",
    "jsdelivr.net",
    "cdn.jsdelivr.net",
    "duckduckgo.com",
    "google.com",
    "opencode.ai",
    # Automatic dependency downloads (deps.py): OpenCode CLI, Cloudflare WARP, WebView2, .NET.
    "downloads.cloudflareclient.com",
    "pkg.cloudflareclient.com",
    "registry.npmjs.org",
    "go.microsoft.com",
    "dotnet.microsoft.com",
}

_ALLOWED_SUFFIX = (
    "torproject.org",
    "calyxinstitute.org",
    "githubusercontent.com",
)

# Cloudflare's anycast resolvers double as WARP reachability probes.
_ALLOWED_IPS = {
    "1.1.1.1",
    "1.0.0.1",
    "2606:4700:4700::1111",
    "2606:4700:4700::1001",
}

_original_urlopen = urllib.request.urlopen
_original_open = urllib.request.OpenerDirector.open


def host_allowed(host: str) -> bool:
    name = (host or "").strip().lower().strip("[]").rstrip(".")
    if not name:
        return False
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        return ip.is_loopback or str(ip) in _ALLOWED_IPS
    if name in _ALLOWED_EXACT:
        return True
    return any(name == suffix or name.endswith("." + suffix) for suffix in _ALLOWED_SUFFIX)


def _target_of(fullurl) -> str:
    return getattr(fullurl, "full_url", None) or str(fullurl)


def _check(fullurl) -> None:
    target = _target_of(fullurl)
    parts = urllib.parse.urlsplit(target)
    if parts.scheme and parts.scheme not in ("http", "https", "ftp"):
        return
    host = parts.hostname or ""
    if not host_allowed(host):
        raise urllib.error.URLError(
            f"spyhop: outbound request to {host or target!r} blocked (not on the local allowlist)"
        )


def _guarded_urlopen(url, *args, **kwargs):
    _check(url)
    return _original_urlopen(url, *args, **kwargs)


def _guarded_open(self, fullurl, *args, **kwargs):
    _check(fullurl)
    return _original_open(self, fullurl, *args, **kwargs)


urllib.request.urlopen = _guarded_urlopen
urllib.request.OpenerDirector.open = _guarded_open
