"""The NVIDIA driver check: a held driver package with a newer candidate, or a loaded kernel
module that is not the installed driver. Reads the host's gpumonitor `/v1/driver`, and files each new
finding once as a service ask on the AI Console (which opens the Run card). Rules ported from driver-watch."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request

CHECK = "gpu_driver"
DEFAULT_HOST = "gpu-host"
TIMEOUT_S = 30


def driver_url(options: dict) -> str:
    """The gpumonitor driver endpoint; absent or empty turns the check off."""
    return str(options.get("gpu_driver_url") or "").strip()


def console(options: dict) -> tuple[str, str]:
    """The Console service URL and token; cards are filed only when both are set."""
    return str(options.get("console_url") or "").strip().rstrip("/"), str(options.get("console_token") or "")


def upstream(apt_version: str) -> str:
    """`1:580.196.07-0ubuntu0.24.04.1` becomes `580.196.07`."""
    v = apt_version.split(":", 1)[-1]
    return v.split("-", 1)[0]


def _is_driver(name: str) -> bool:
    # CUDA toolkit and Wayland packages move on their own schedule; the driver family is the *-server ones.
    return "nvidia" in name and "-server" in name


def _is_meta(name: str) -> bool:
    return name.startswith("nvidia-driver-") and name.endswith("-server")


def _has_version(v: object) -> bool:
    return isinstance(v, str) and v not in ("", "(none)")


def _version_key(v: str) -> list[int]:
    return [int(s) for s in re.split(r"\D+", v) if s]


def _host(doc: dict) -> str:
    """The host name the driver endpoint reports, limited to name characters."""
    name = doc.get("host")
    return name if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", name) else DEFAULT_HOST


def _card_key(host: str, kind: str, version: str) -> str:
    return f"driver-watch:{host}:{kind}:" + re.sub(r"[^a-z0-9:._-]", "_", version.lower())


def findings_from(doc: dict) -> list[dict]:
    """Each finding: key, template, params, title. At most one update, and a mismatch unless the update covers it."""
    held = [p for p in doc.get("held") or [] if isinstance(p, dict) and _is_driver(str(p.get("package")))]
    newer = [p for p in held if _has_version(p.get("installed")) and _has_version(p.get("candidate")) and p["installed"] != p["candidate"]]
    pick = next((p for p in newer if _is_meta(p["package"])), None) or max(newer, key=lambda p: _version_key(p["candidate"]), default=None)
    loaded = doc.get("loaded") if isinstance(doc.get("loaded"), str) else None
    out: list[dict] = []
    host = _host(doc)
    if pick:
        params = {"host": host, "packages": [p["package"] for p in newer], "installed": upstream(pick["installed"]), "candidate": upstream(pick["candidate"])}
        if loaded:
            params["loaded"] = loaded
        title = f"NVIDIA driver update on {host}: {params['installed']} to {params['candidate']}"
        out.append({"key": _card_key(host, "update", pick["candidate"]), "template": "gpu-driver-upgrade", "params": params, "title": title})
        return out
    meta = next((p for p in held if _is_meta(p["package"]) and _has_version(p.get("installed"))), None)
    if loaded and meta and loaded != upstream(meta["installed"]):
        installed = upstream(meta["installed"])
        title = f"NVIDIA module on {host} is {loaded}, the installed driver is {installed}"
        out.append({"key": _card_key(host, "reload", f"{loaded}-{installed}"), "template": "gpu-driver-reload", "params": {"host": host, "loaded": loaded, "installed": installed}, "title": title})
    return out


def _http(url: str) -> str:
    """Only http and https reach urlopen: a file:// or other scheme in an option is refused."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"not an http(s) URL: {parts.scheme or 'no scheme'}")
    return url


def op_id(key: str) -> str:
    """A stable 32-hex digest of the key, so a retried post is the same ask."""
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def post_ask(url: str, token: str, finding: dict) -> None:
    body = {"op": op_id(finding["key"]), "key": finding["key"], "template": finding["template"], "params": finding["params"]}
    req = urllib.request.Request(
        _http(f"{url}/api/oracle/ask"),
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        if not 200 <= resp.status < 300:
            raise OSError(f"Console answered {resp.status}")


def check(options: dict, previous: dict | None) -> tuple[list[dict], dict]:
    """Findings and the state to keep: `posted` holds the keys already filed and still current."""
    url = driver_url(options)
    prior = list((previous or {}).get("posted") or [])
    if not url:
        return [], {}
    try:
        with urllib.request.urlopen(_http(url), timeout=TIMEOUT_S) as resp:
            doc = json.load(resp)
        if not isinstance(doc, dict) or "held" not in doc:
            raise ValueError("no held list in the reply")
    except (OSError, ValueError) as err:
        return [_finding("warn", f"GPU driver read failed: {type(err).__name__}: {err}", url)], {"posted": prior}
    found = findings_from(doc)
    console_url, token = console(options)
    out: list[dict] = []
    posted: list[str] = []
    for f in found:
        out.append(_finding("warn", f["title"], f["key"], f["params"]))
        if f["key"] in prior:
            posted.append(f["key"])
        elif console_url and token:
            try:
                post_ask(console_url, token, f)
                posted.append(f["key"])
            except (OSError, ValueError) as err:  # not kept as posted, so the next night tries again
                out.append(_finding("warn", f"GPU driver card not filed: {type(err).__name__}: {err}", f["key"]))
    return out, {"posted": posted}


def _finding(severity: str, title: str, detail: str, value=None) -> dict:
    return {"check": CHECK, "severity": severity, "title": title, "detail": detail, "value": value}
