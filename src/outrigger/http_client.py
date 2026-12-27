"""HTTP from the process running the tool (laptop/CI).

Builds a combined CA bundle (certifi + macOS `/Library/Keychains/System.keychain` when present) so
corporate TLS-inspection CAs (e.g. Netskope) trusted by macOS Keychain work automatically across
`requests` (including `Session(trust_env=False)`), `boto3`/`botocore`, `urllib.request`, `httpx`,
and `ssl.create_default_context()` without the verify switch (Options.verify_env set to 0).

Also hooks `requests.Session.merge_environment_settings` so:
1. Every `requests` call honors the verify switch and `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`
   even on sessions with `trust_env = False`.
2. Hosts outside Options.internal_suffixes never inherit a local SOCKS tunnel (`socks5h://127.0.0.1:...`)
   from `$ALL_PROXY` / `$HTTP(S)_PROXY` unless `proxies` was explicitly passed.

Call `configure(...)` at startup to name the environment variables, the cache file and the internal hosts.
"""
from __future__ import annotations

import os
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import certifi
import requests
import requests.adapters
import requests.sessions
import requests.utils

from . import request_log


class Options:
    """What the tool tells this module about itself. Defaults name nothing outside outrigger."""

    verify_env = "OUTRIGGER_SSL_VERIFY"  # set to 0 to turn TLS verification off for one command
    cache_env = "OUTRIGGER_CA_BUNDLE_CACHE"  # overrides the cache file
    cache_file: Path = Path.home() / ".outrigger" / "ca-bundle.pem"
    tag = "outrigger-ca-bundle"  # first line of the cached bundle, and the name of its temp-dir copy
    internal_suffixes: tuple = ()  # host suffixes of the tool's own internal network; other hosts ignore a local tunnel


options = Options()
_configured_once = False


def configure(**values: Any) -> None:
    """Set any of Options' fields, then rebuild the CA bundle and hooks so the new values take effect."""
    global _configured_once
    for name, value in values.items():
        if not hasattr(Options, name):
            raise TypeError(f"no such option: {name}")
        setattr(options, name, tuple(value) if isinstance(value, list) else value)
    if _configured_once:
        configure_tls()


def trust_hint() -> str:
    return (
        "TLS verify failed in this Python (common on macOS/OpenSSL 3 with a strict or corporate CA store). "
        "The server may still be reachable from a browser or from its own network. "
        f"Try {options.verify_env}=0 for this command only, or set SSL_CERT_FILE / REQUESTS_CA_BUNDLE."
    )

SYSTEM_KEYCHAIN = "/Library/Keychains/System.keychain"

_ORIG_CERTIFI_WHERE = certifi.where
_ORIG_LOAD_DEFAULT_CERTS = ssl.SSLContext.load_default_certs
_ORIG_MERGE_ENV = requests.sessions.Session.merge_environment_settings
_CA_BUNDLE_PATH: str | None = None
_CONFIGURED = False


def _cache_candidates() -> list[Path]:
    override = os.environ.get(options.cache_env)
    if override:
        return [Path(override)]
    uid = getattr(os, "getuid", lambda: 0)()
    return [
        Path(options.cache_file),
        Path(tempfile.gettempdir()) / f"{options.tag}-{uid}.pem",
    ]


def _first_line(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return fh.readline().rstrip("\r\n")
    except OSError:
        return ""


def _extract_keychain_pems(kc_path: Path) -> str:
    """Fallback when macOS sandbox blocks `security find-certificate`: scan kych file for X.509 DER certs."""
    try:
        data = kc_path.read_bytes()
    except OSError:
        return ""
    pems: list[str] = []
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    i = 0
    limit = len(data) - 8
    while i < limit:
        if data[i] == 0x30 and data[i + 1] == 0x82 and data[i + 4] == 0x30 and data[i + 5] == 0x82:
            total_len = 4 + ((data[i + 2] << 8) | data[i + 3])
            if 200 <= total_len <= 16384 and i + total_len <= len(data):
                der = data[i : i + total_len]
                try:
                    ctx.load_verify_locations(cadata=der)
                    pems.append(ssl.DER_cert_to_PEM_cert(der).strip())
                    i += total_len
                    continue
                except ssl.SSLError:
                    pass
        i += 1
    return "\n".join(pems)


def build_ca_bundle(
    *,
    keychain: str = SYSTEM_KEYCHAIN,
    platform: str | None = None,
    cache_paths: list[Path] | None = None,
) -> str:
    """Return a PEM bundle path combining certifi with macOS System.keychain (cached by mtime)."""
    base_pem = _ORIG_CERTIFI_WHERE()
    plat = platform or sys.platform
    kc_path = Path(keychain)
    base_path = Path(base_pem)
    if plat != "darwin" or not kc_path.is_file() or not base_path.is_file():
        return base_pem

    try:
        header = f"# {options.tag} certifi={base_path.stat().st_mtime_ns} keychain={kc_path.stat().st_mtime_ns}"
    except OSError:
        return base_pem

    candidates = cache_paths if cache_paths is not None else _cache_candidates()
    for candidate in candidates:
        if _first_line(candidate) == header:
            return str(candidate)

    try:
        proc = request_log.run(
            ["security", "find-certificate", "-a", "-p", str(kc_path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None

    extra_pems = (
        proc.stdout.strip()
        if proc is not None and proc.returncode == 0 and "-----BEGIN CERTIFICATE-----" in proc.stdout
        else _extract_keychain_pems(kc_path)
    )
    if "-----BEGIN CERTIFICATE-----" not in extra_pems:
        for candidate in candidates:
            try:
                if candidate.is_file() and candidate.stat().st_size > 0:
                    return str(candidate)
            except OSError:
                continue
        return base_pem

    try:
        combined = f"{header}\n{base_path.read_text(encoding='utf-8').rstrip()}\n{extra_pems}\n"
    except OSError:
        return base_pem

    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text(combined, encoding="utf-8")
            return str(candidate)
        except OSError:
            continue
    return base_pem


def system_ca_bundle() -> str:
    """Active CA bundle path: explicit env override if set, else the combined certifi + system keychain bundle."""
    env_bundle = (
        os.environ.get("SSL_CERT_FILE")
        or os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("AWS_CA_BUNDLE")
    )
    if env_bundle:
        return env_bundle
    if _CA_BUNDLE_PATH and os.path.isfile(_CA_BUNDLE_PATH):
        return _CA_BUNDLE_PATH
    return build_ca_bundle()


def requests_verify() -> bool | str:
    """TLS verification for HTTPS from this process. Set Options.verify_env to 0 when a corporate MITM breaks
    Python's default CA bundle (curl may still work). SSL_CERT_FILE / REQUESTS_CA_BUNDLE override when set."""
    if os.environ.get(options.verify_env, "1").strip().lower() in ("0", "false", "no"):
        return False
    bundle = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    return bundle if bundle else True


def _is_local_socks_proxy(proxy_url: str) -> bool:
    parsed = urlsplit(str(proxy_url).strip())
    return parsed.scheme.lower().startswith("socks") and (parsed.hostname or "").lower() in (
        "127.0.0.1",
        "localhost",
        "::1",
    )


def _merge_environment_settings(
    self: requests.Session, url: Any, proxies: Any, stream: Any, verify: Any, cert: Any
) -> dict[str, Any]:
    had_explicit_proxies = bool(proxies) or bool(self.proxies)
    settings = _ORIG_MERGE_ENV(self, url, proxies, stream, verify, cert)
    if (verify is True or verify is None) and self.verify is True:
        resolved = requests_verify()
        if resolved is False:
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            settings["verify"] = False
        elif isinstance(resolved, str):
            settings["verify"] = resolved
    if not had_explicit_proxies and settings.get("proxies"):
        host = (urlsplit(str(url)).hostname or "").lower()
        internal = any(host.endswith(s) for s in options.internal_suffixes)
        if host and not internal and host not in ("127.0.0.1", "localhost", "::1"):
            vals = [v for k, v in settings["proxies"].items() if k != "no_proxy" and v]
            if vals and all(_is_local_socks_proxy(v) for v in vals):
                settings["proxies"] = {}
    return settings


def _load_default_certs(self: ssl.SSLContext, purpose: Any = ssl.Purpose.SERVER_AUTH) -> None:
    _ORIG_LOAD_DEFAULT_CERTS(self, purpose)
    bundle = system_ca_bundle()
    if bundle and os.path.isfile(bundle):
        try:
            self.load_verify_locations(cafile=bundle)
        except ssl.SSLError:
            pass


def configure_tls() -> str:
    """Install the combined CA bundle and requests/ssl hooks process-wide (idempotent)."""
    global _CA_BUNDLE_PATH, _CONFIGURED
    _CA_BUNDLE_PATH = build_ca_bundle()
    certifi.where = system_ca_bundle
    if hasattr(certifi, "core"):
        certifi.core.where = system_ca_bundle  # type: ignore[attr-defined]
    requests.utils.DEFAULT_CA_BUNDLE_PATH = _CA_BUNDLE_PATH
    requests.adapters.DEFAULT_CA_BUNDLE_PATH = _CA_BUNDLE_PATH
    botocore_http = sys.modules.get("botocore.httpsession")
    if botocore_http is not None and hasattr(botocore_http, "where"):
        botocore_http.where = system_ca_bundle  # type: ignore[attr-defined]
    if not _CONFIGURED:
        requests.sessions.Session.merge_environment_settings = _merge_environment_settings  # type: ignore[method-assign]
        ssl.SSLContext.load_default_certs = _load_default_certs  # type: ignore[method-assign]
        _CONFIGURED = True
    return _CA_BUNDLE_PATH


configure_tls()
_configured_once = True


def request(
    method: str,
    url: str,
    *,
    timeout: float = 30,
    headers: dict[str, str] | None = None,
    data: str | bytes | None = None,
) -> requests.Response:
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    try:
        with requests.Session() as session:
            session.trust_env = False
            return session.request(
                method.upper(), url, headers=hdrs, data=data, timeout=timeout, verify=requests_verify()
            )
    except requests.exceptions.SSLError as exc:
        raise requests.exceptions.SSLError(f"{exc} — {trust_hint()}") from exc


class DryResponse:
    """What urlopen returns in a dry run: an empty 200 answer, usable in a `with` like the real response. Reading it
    marks the request's entry as used (see request_log)."""

    headers: dict[str, str] = {}

    def __init__(self, entry: Any = None) -> None:
        self._entry = entry

    def _used(self) -> None:
        if self._entry is not None:
            self._entry["answer_used"] = True

    @property
    def status(self) -> int:
        self._used()
        return 200

    def read(self, *args: Any) -> bytes:
        self._used()
        return b""

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "DryResponse":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def urlopen(
    url: str,
    *,
    timeout: float = 30,
    headers: dict[str, str] | None = None,
    context: Any = None,
    proxy: str | None = None,
) -> Any:
    """GET with urllib, for code that cannot use requests. Recorded by --show-request like a requests call.

    Returns the response (use it in a `with`). An HTTP error answer (4xx/5xx) is recorded and raised, as urllib
    raises it. `context` is an ssl context; `proxy` is an http(s) proxy URL. Only code in this module imports urllib.
    """
    import urllib.request

    hdrs = dict(headers or {})
    handlers: list[Any] = [urllib.request.HTTPSHandler(context=context)]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, method="GET", headers=hdrs)
    entry = request_log.record("GET", url, hdrs)
    if request_log.dry():
        request_log.set_status(entry, "offline: not sent")
        return DryResponse(entry)
    try:
        response = opener.open(req, timeout=timeout)
    except urllib.request.HTTPError as e:
        request_log.set_status(entry, f"HTTP {e.code}")
        raise
    except Exception as e:
        request_log.set_status(entry, f"no response: {type(e).__name__}")
        raise
    request_log.set_status(entry, f"HTTP {response.status}")
    return response
