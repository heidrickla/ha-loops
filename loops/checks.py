"""The check suite. Each check reads one thing through the Supervisor or Home Assistant API
and returns findings; a finding that is fixed leaves its check behind, so the suite only grows.

A finding: {"check", "severity": info|warn|action, "title", "detail", "value"}.
Every check is read-only. Standard library only.
"""

from __future__ import annotations

import base64
import collections
import datetime as dt
import http.client
import io
import json
import os
import re
import socket
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import gpu_driver

SUPERVISOR = "http://supervisor"
LOG_LINE = re.compile(r"^\S+ \S+ (\w+) \(([\w-]+)\) \[([\w.-]+)\] (.*)$")
# s6 prints this once Core has exited. What Core logged in its last seconds before it is the stop
# itself: a poll racing the closed HTTP session, say.
CORE_EXIT = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] INFO: Home Assistant Core finish process")
STOP_TAIL_S = 15.0
METRIC = re.compile(r"^monitor_status\{(.*)\} (\S+)$")
LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


class _UnixConnection(http.client.HTTPConnection):
    """HTTP over the Supervisor's Unix socket, which names the caller, so no token is sent."""

    def __init__(self, path: str, timeout: float):
        super().__init__("supervisor", timeout=timeout)
        self.socket_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class Api:
    """Supervisor and core reads. Over the Unix socket the Supervisor gives every add-on (`SUPERVISOR_SOCKET`) when
    one is set; with `base` given, or no socket, over HTTP with the add-on's own token."""

    def __init__(self, token: str, base: str | None = None, timeout: int = 60, socket_path: str | None = None):
        self.token = token
        self.timeout = timeout
        self.socket_path = socket_path if base is None else None
        if base is None and socket_path is None:
            self.socket_path = os.environ.get("SUPERVISOR_SOCKET") or None
        self.base = base or SUPERVISOR

    def _send(self, method: str, path: str, body: bytes | None = None, content_type: str | None = None) -> tuple[int, bytes]:
        """One request; the status and body, whatever the status. Raises OSError when nothing answers."""
        headers = {}
        if content_type:
            headers["Content-Type"] = content_type
        if self.socket_path:
            conn = _UnixConnection(self.socket_path, self.timeout)
            try:
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()
        headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(f"{self.base}{path}", data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()

    def get(self, path: str, raw: bool = False):
        status, body = self._send("GET", path)
        if status >= 400:
            raise urllib.error.HTTPError(f"{self.base}{path}", status, f"HTTP {status}", http.client.HTTPMessage(), io.BytesIO(body))
        if raw:
            return body.decode("utf-8", "replace")
        doc = json.loads(body)
        return doc.get("data", doc) if isinstance(doc, dict) else doc

    def core(self, path: str):
        return self.get(f"/core/api{path}")

    def post_core(self, path: str, body: dict) -> int:
        return self._send("POST", f"/core/api{path}", json.dumps(body).encode(), "application/json")[0]


def finding(check: str, severity: str, title: str, detail: str = "", value=None) -> dict:
    return {"check": check, "severity": severity, "title": title, "detail": detail, "value": value}


# ------------------------------------------------------------------ checks


def core_version(api: Api) -> list[dict]:
    info = api.get("/core/info")
    if info.get("update_available"):
        return [
            finding(
                "core_version",
                "info",
                f"Home Assistant {info.get('version')} -> {info.get('version_latest')} available",
                "Read the release post before applying; back up first.",
                info.get("version_latest"),
            )
        ]
    return []


def installed_addons(api: Api) -> list[dict]:
    """The installed add-ons from `/supervisor/info`, which the default role may read; the `/addons`
    list needs the manager role."""
    addons = (api.get("/supervisor/info") or {}).get("addons")
    if not isinstance(addons, list):
        raise RuntimeError("/supervisor/info carries no add-on list")
    return addons


def host_gateway(api: Api) -> str:
    """The IPv4 default gateway of the host's primary interface, from `/network/info`; empty when none."""
    interfaces = (api.get("/network/info") or {}).get("interfaces") or []
    for iface in sorted(interfaces, key=lambda i: not i.get("primary")):
        gateway = (iface.get("ipv4") or {}).get("gateway")
        if gateway:
            return str(gateway)
    return ""


def addon_updates(api: Api) -> list[dict]:
    out = []
    for a in installed_addons(api):
        if a.get("update_available"):
            out.append(finding("addon_updates", "info", f"Add-on {a.get('name')} {a.get('version')} -> {a.get('version_latest')}", a.get("slug", ""), a.get("slug")))
    return out


def supervisor_issues(api: Api) -> list[dict]:
    info = api.get("/resolution/info")
    out = []
    for issue in info.get("issues", []):
        # Supervisor counts only full backups; Home Assistant's automatic ones are partial, so backup_age
        # (any backup holding Home Assistant) owns the action.
        if issue.get("type") == "no_current_backup":
            out.append(finding("supervisor_issues", "info", "Supervisor issue: no_current_backup (counts full backups only)", "see backup_age", issue.get("uuid")))
            continue
        out.append(finding("supervisor_issues", "action", f"Supervisor issue: {issue.get('type')} on {issue.get('context')}", str(issue.get("reference") or ""), issue.get("uuid")))
    for item in info.get("unhealthy", []):
        out.append(finding("supervisor_issues", "action", f"Supervisor unhealthy: {item}", "", item))
    for item in info.get("unsupported", []):
        out.append(finding("supervisor_issues", "warn", f"Supervisor unsupported: {item}", "", item))
    return out


def backup_age(api: Api, max_age_days: int, now: dt.datetime) -> list[dict]:
    # An add-on's own partial backup is no restore point for Home Assistant.
    backups = [b for b in api.get("/backups/info").get("backups", []) if b.get("type") == "full" or (b.get("content") or {}).get("homeassistant")]
    if not backups:
        return [finding("backup_age", "action", "No backup holds Home Assistant", "ha backups new --filename <name>.tar", None)]
    newest = max(dt.datetime.fromisoformat(b["date"].replace("Z", "+00:00")) for b in backups if b.get("date"))
    age = (now - newest).total_seconds() / 86400
    if age > max_age_days:
        return [finding("backup_age", "action", f"Newest backup is {age:.1f} days old", f"limit {max_age_days} days; {len(backups)} backups kept", round(age, 1))]
    return []


def disk(api: Api, warn_percent: int) -> list[dict]:
    host = api.get("/host/info")
    used, total = host.get("disk_used"), host.get("disk_total")
    if used and total:
        pct = 100.0 * used / total
        if pct > warn_percent:
            return [finding("disk", "warn", f"Host disk {pct:.0f}% used", f"{used:.1f} of {total:.1f} GB", round(pct, 1))]
    return []


def unavailable_entities(api: Api, previous: set[str] | None, warn_delta: int) -> tuple[list[dict], set[str]]:
    states = api.core("/states")
    current = {s["entity_id"] for s in states if s.get("state") in ("unavailable", "unknown")}
    out = []
    if previous is not None:
        new = sorted(current - previous)
        if len(current) - len(previous) >= warn_delta:
            out.append(
                finding("unavailable_entities", "warn", f"{len(current)} entities unavailable or unknown, {len(current) - len(previous)} more than the last run", ", ".join(new[:20]), len(current))
            )
        elif new:
            out.append(finding("unavailable_entities", "info", f"{len(new)} entities newly unavailable or unknown", ", ".join(new[:20]), len(new)))
    else:
        out.append(finding("unavailable_entities", "info", f"{len(current)} of {len(states)} entities unavailable or unknown", "first run; deltas start tomorrow", len(current)))
    return out, current


# Each check below reports only what is new since the previous run, so a known-dead sensor does not
# re-nag.
BATTERY_LOW = 20
SAFETY_CLASSES = {"smoke", "gas", "carbon_monoxide", "moisture", "safety", "problem", "door", "window", "connectivity", "battery"}
REF_DOMAINS = {
    "alarm_control_panel",
    "binary_sensor",
    "sensor",
    "switch",
    "light",
    "lock",
    "device_tracker",
    "update",
    "button",
    "number",
    "select",
    "climate",
    "cover",
    "fan",
    "media_player",
    "person",
    "zone",
    "input_boolean",
    "input_number",
    "input_select",
    "input_text",
    "automation",
    "script",
    "scene",
}
# A name followed by "(" is a template method call (`lock.split('.')`), not an entity id.
REF = re.compile(r"\b([a-z_]+)\.([a-z0-9_]+)\b(?!\s*\()")
SERVICE_OBJ = re.compile(
    r"^(turn_on|turn_off|toggle|reload|set_.*|.*_set|open_cover|close_cover|stop_cover|lock|unlock|arm_.*|alarm_.*|"
    r"disarm|trigger|press|select_.*|install|increment|decrement|start|stop|create|remove|update|apply|send_.*|.*_command)$"
)


def _new(check: str, severity: str, noun: str, current: dict[str, str], previous: dict[str, str] | None) -> list[dict]:
    """One finding for the keys whose value is new or changed since the previous run."""
    new = {k: v for k, v in current.items() if previous is None or previous.get(k) != v}
    if not new:
        return []
    items = [f"{k} ({v})" if v else k for k, v in sorted(new.items())]
    first = " (first run: everything current)" if previous is None else ""
    return [finding(check, severity, f"{len(new)} {noun}{first}", ", ".join(items[:20]), sorted(new))]


def device_health(api: Api, previous: dict | None) -> tuple[list[dict], dict]:
    """Safety-class devices and locks gone unavailable, batteries under 20 %, and pending updates that
    core_version and addon_updates do not already report."""
    offline, low, updates = {}, {}, {}
    # A local add-on's update entity has no hassio icon, so add-ons are matched by name as well.
    addons = {a.get("name") for a in installed_addons(api)}
    for s in api.core("/states"):
        eid, st, attr = s.get("entity_id", ""), s.get("state", ""), s.get("attributes") or {}
        if st == "unavailable" and (attr.get("device_class") in SAFETY_CLASSES or eid.startswith("lock.")):
            offline[eid] = ""
        if attr.get("device_class") == "battery" or eid.endswith("_battery"):
            try:
                if float(st) < BATTERY_LOW:
                    low[eid] = f"{st}%"
            except ValueError:
                pass
        picture = str(attr.get("entity_picture") or "")
        supervised = eid.startswith("update.home_assistant_") or "/api/hassio/addons/" in picture or attr.get("title") in addons
        if eid.startswith("update.") and st == "on" and not supervised:
            updates[eid] = f"{attr.get('title') or attr.get('friendly_name') or eid} -> {attr.get('latest_version', '?')}"

    def before(key: str) -> dict | None:
        return None if previous is None else previous.get(key, {})

    out = _new("safety_devices", "action", "safety devices or locks newly unavailable", offline, before("offline"))
    out += _new("battery_low", "warn", f"batteries newly under {BATTERY_LOW}%", low, before("low_battery"))
    out += _new("pending_updates", "info", "updates newly available", updates, before("updates"))
    return out, {"offline": offline, "low_battery": low, "updates": updates}


HARNESS_KEYS = {"version_regressed", "window_regressed"}


def harness_regressions(api: Api, previous: dict | None) -> tuple[list[dict], dict]:
    """Agent Harness Performance Tracker regression sensors that are on, found by the attributes only
    that integration sets. The value names the gates that fired, not their figures, so a regression
    that holds is not reported again each night."""
    regressed = {}
    for s in api.core("/states"):
        eid, attr = s.get("entity_id", ""), s.get("attributes") or {}
        if not eid.startswith("binary_sensor.") or not attr.keys() >= HARNESS_KEYS or s.get("state") != "on":
            continue
        why = [gate for gate in ("version", "window") if attr.get(f"{gate}_regressed")]
        tasks = sorted(str(t) for t in attr.get("regressed_tasks") or [])
        if tasks:
            why.append("tasks " + ", ".join(tasks[:5]))
        regressed[eid] = "; ".join(why) or "on"
    return _new("harness_regressed", "warn", "agent harnesses newly regressed", regressed, previous), regressed


# The item keys and attributes that only Automation Monitor's two sensors and Breakage Radar's
# affected sensor carry; entity ids can be renamed, these cannot.
FAILED_ITEM = {"entity_id", "error_message", "error_step", "consecutive_failures"}
LINKED_ITEM = {"entity_id", "unavailable_since", "referenced_by"}
RADAR_KEYS = {"findings", "schedule", "broken_now", "imminent", "index_url"}


def _items(attr: dict, key: str, keys: set[str]) -> list[dict] | None:
    value = attr.get(key)
    if not isinstance(value, list) or not all(isinstance(i, dict) and i.keys() >= keys for i in value):
        return None
    return value


def monitors(api: Api, previous: dict | None) -> tuple[list[dict], dict]:
    """What Automation Monitor and Breakage Radar hold, reported when new: automations failing at
    run time, entities automations use that went unavailable, and custom integrations using an API
    Home Assistant removes (warn when broken now or within the radar's alert window).

    Each integration is found by its sensors. One never seen is not installed and is silent; one
    seen in an earlier run whose sensors are gone, or Automation Monitor with one of its two, raises."""
    failed: dict[str, str] | None = None
    linked: dict[str, str] | None = None
    radar: dict | None = None
    for s in api.core("/states"):
        eid, attr = s.get("entity_id", ""), s.get("attributes") or {}
        if not eid.startswith("sensor."):
            continue
        if (rows := _items(attr, "automations", FAILED_ITEM)) is not None:
            failed = {r["entity_id"]: str(r.get("error_step") or "") for r in rows}
        elif (rows := _items(attr, "entities", LINKED_ITEM)) is not None:
            linked = {r["entity_id"]: f"used by {len(r.get('referenced_by') or [])}" for r in rows}
        elif attr.keys() >= RADAR_KEYS:
            radar = attr
    previous = previous or {}
    seen_monitor = previous.get("failed") is not None or previous.get("linked") is not None
    seen_radar = previous.get("near") is not None or previous.get("later") is not None
    missing = []
    if (failed is None) != (linked is None) or (failed is None and seen_monitor):
        missing += [n for n, v in (("failed automations", failed), ("linked entities", linked)) if v is None]
    if radar is None and seen_radar:
        missing.append("breakage radar")
    if missing:
        raise RuntimeError("no sensor found for " + ", ".join(missing))

    def before(key: str) -> dict:
        return previous.get(key) or {}

    out: list[dict] = []
    state: dict = {}
    if failed is not None and linked is not None:
        out += _new("automation_failures", "warn", "automations newly failing at run time", failed, before("failed"))
        out += _new("linked_unavailable", "warn", "entities that automations use newly unavailable", linked, before("linked"))
        state |= {"failed": failed, "linked": linked}
    if radar is not None:
        soon = set(radar.get("broken_now") or {}) | set(radar.get("imminent") or {})
        later: dict[str, str] = {}
        near: dict[str, str] = {}
        for f in radar.get("findings") or []:
            domain, release = str(f.get("domain") or ""), str(f.get("breaks_in") or "")
            bucket = near if domain in soon else later
            if domain and (domain not in bucket or release < bucket[domain]):
                bucket[domain] = release
        out += _new("breakage_imminent", "warn", "custom integrations newly breaking now or within the radar's window", near, before("near"))
        out += _new("breakage_upcoming", "info", "custom integrations newly found using an API Home Assistant removes", later, before("later"))
        state |= {"near": near, "later": later}
    return out, state


def broken_refs(api: Api, previous: list[str] | None) -> tuple[list[dict], list[str]]:
    """Entity-shaped tokens in automation and script configs that name no live entity. Candidates for
    review, never fixed here: the match is textual, so a few are false positives."""
    states = api.core("/states")
    live = {s["entity_id"] for s in states}
    refs: set[str] = set()
    devices = 0
    read = 0
    skipped: list[str] = []
    errors: list[tuple[str, str, str]] = []
    for s in states:
        eid, attr = s["entity_id"], s.get("attributes") or {}
        if eid.startswith("automation.") and attr.get("id"):
            path = f"/config/automation/config/{attr['id']}"
        elif eid.startswith("script."):
            path = f"/config/script/config/{eid.split('.', 1)[1]}"
        else:
            continue
        try:
            text = json.dumps(api.core(path))
        except urllib.error.HTTPError as err:
            if err.code == 404:
                skipped.append(eid)
                continue
            body = err.read().decode("utf-8", "replace")
            try:
                message = json.loads(body).get("message", "")
            except (ValueError, AttributeError):
                message = ""
            errors.append((eid, eid.split(".", 1)[0], f"HTTP {err.code}" + (f": {message}" if message else "")))
            continue
        except Exception as err:
            errors.append((eid, eid.split(".", 1)[0], f"{type(err).__name__}: {err}"))
            continue
        read += 1
        devices += text.count('"device_id"')
        refs |= {f"{d}.{o}" for d, o in REF.findall(text) if d in REF_DOMAINS and not SERVICE_OBJ.match(o)}
    # Silence must mean "looked and found nothing": no config read, or configs with neither an entity
    # nor a device in any of them, is a failure to look. UI device actions name devices only.
    if any(s["entity_id"].startswith(("automation.", "script.")) for s in states) and not (read and (refs or devices)) and not (skipped or errors):
        raise RuntimeError(f"read {read} automation or script configs and found {len(refs)} entity references and {devices} device references")
    broken = sorted(refs - live)
    out = _new("broken_refs", "warn", "automation or script references to entities that do not exist", dict.fromkeys(broken, ""), dict.fromkeys(previous, "") if previous is not None else None)
    if skipped:
        out.append(finding("broken_refs", "info", f"{len(skipped)} automation or script configs not UI-managed (404)", f"Skipped {len(skipped)}: {', '.join(skipped)}"))
    if errors and not read and not skipped and len({message for _, _, message in errors}) == 1:
        files = ", ".join(sorted({"automations.yaml" if kind == "automation" else "scripts.yaml" for _, kind, _ in errors}))
        message = errors[0][2]
        hint = " A !secret in a UI-managed file can cause this." if "Secrets not supported" in message else ""
        out.append(finding("broken_refs", "warn", f"Cannot read {len(errors)} automation or script configs: {message}; check {files}", f"Affected: {', '.join(eid for eid, _, _ in errors)}.{hint}"))
    else:
        out.extend(finding("broken_refs", "warn", f"Cannot read {eid} config: {message}") for eid, _, message in errors)
    return out, broken


# One recurring error is one signature: the varying parts of a message are replaced.
SIGNATURE_SUBS = [
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<uuid>"),
    (re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I), "<mac>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"'[^']*'|\"[^\"]*\""), "<s>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{8,}\b", re.I), "<h>"),
    (re.compile(r"\d+(?:\.\d+)?"), "<n>"),
]


def signature(level: str, logger: str, message: str) -> str:
    for pattern, token in SIGNATURE_SUBS:
        message = pattern.sub(token, message)
    return f"{level} {logger}: {message[:160]}"


def _logged_at(line: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(" ".join(line.split(" ", 2)[:2]), "%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        return None


def snapshot(api: Api, lines: int = 2000) -> dict:
    """Unavailable or unknown entities and ERROR/WARNING log signatures, read now.

    A deploy check can take one before a change and two after it, and report only what is new in
    both after-readings.
    `stop_signatures` counts the occurrences logged within STOP_TAIL_S of Core's last line before
    an exit, so the check can tell a restart's own noise from what the change broke."""
    states = api.core("/states")
    text = api.get(f"/core/logs?lines={lines}", raw=True)
    sigs: collections.Counter = collections.Counter()
    during_stop: collections.Counter = collections.Counter()
    run: list[tuple[dt.datetime, str]] = []
    last: dt.datetime | None = None
    for raw in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw).rstrip()
        if CORE_EXIT.match(line):
            if last is not None:
                edge = last - dt.timedelta(seconds=STOP_TAIL_S)
                during_stop.update(sig for at, sig in run if at >= edge)
            run, last = [], None
            continue
        m = LOG_LINE.match(line)
        if not m:
            continue
        at = _logged_at(line)
        if at is not None:
            last = at
        if m.group(1) in ("ERROR", "WARNING"):
            sig = signature(m.group(1), m.group(3), m.group(4))
            sigs[sig] += 1
            if at is not None:
                run.append((at, sig))
    return {
        "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "entities": len(states),
        "unavailable": sorted(s["entity_id"] for s in states if s.get("state") in ("unavailable", "unknown")),
        "log_signatures": dict(sigs),
        "stop_signatures": dict(during_stop),
    }


def core_log_errors(api: Api, lines: int) -> list[dict]:
    text = api.get(f"/core/logs?lines={lines}", raw=True)
    levels: collections.Counter = collections.Counter()
    loggers: collections.Counter = collections.Counter()
    for raw in text.splitlines():
        m = LOG_LINE.match(re.sub(r"\x1b\[[0-9;]*m", "", raw).rstrip())
        if not m:
            continue
        level, _thread, logger, _msg = m.groups()
        if level in ("ERROR", "WARNING"):
            levels[level] += 1
            loggers[logger] += 1
    if not levels:
        return []
    top = ", ".join(f"{name} x{n}" for name, n in loggers.most_common(5))
    severity = "warn" if levels["ERROR"] else "info"
    return [finding("core_log_errors", severity, f"Core log: {levels['ERROR']} errors, {levels['WARNING']} warnings in the last {lines} lines", top, dict(levels))]


def down_monitors(metrics: str, ignore: frozenset[str] = frozenset()) -> list[str]:
    """Monitors whose status is 0, minus `ignore`: monitors of machines that are off unless a job
    needs them, where down is the normal state."""
    down = []
    for line in metrics.splitlines():
        m = METRIC.match(line)
        if m and m.group(2) == "0":
            name = dict(LABEL.findall(m.group(1))).get("monitor_name", "?")
            if name not in ignore:
                down.append(name)
    return down


# The Uptime Kuma add-on of the community repository serves on this port inside the add-on network.
KUMA_PORT = 3001


def kuma_url(options: dict, addons: list[dict]) -> str:
    """`kuma_url`, else the installed Uptime Kuma add-on by its host name; empty when neither."""
    url = str(options.get("kuma_url") or "").strip()
    if url:
        return url
    for a in addons:
        slug = str(a.get("slug") or "")
        if slug.split("_", 1)[-1] == "uptime-kuma":
            return f"http://{slug.replace('_', '-')}:{KUMA_PORT}"
    return ""


def kuma_down(url: str, key: str, ignore: frozenset[str] = frozenset()) -> list[dict]:
    if not key:
        return []
    if not url:
        return [finding("kuma_down", "warn", "Uptime Kuma: kuma_api_key is set, but kuma_url is empty and no Uptime Kuma add-on is installed", "set kuma_url", None)]
    auth = base64.b64encode(f":{key}".encode()).decode()
    req = urllib.request.Request(f"{url.rstrip('/')}/metrics", headers={"Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8", "replace")
    down = down_monitors(text, ignore)
    return [finding("kuma_down", "action", f"Uptime Kuma: {len(down)} monitors down", ", ".join(down), down)] if down else []


MEMORY_REVIEW_MAX_AGE_H = 26.0


def memory_url(options: dict) -> str:
    """The agent-memory service; absent or empty turns the check off."""
    return str(options.get("memory_url") or "").strip()


def memory_review(url: str, now: dt.datetime) -> list[dict]:
    """The agent-memory add-on's nightly candidate review, read from its `/health`. Info when it ran
    within a day; warn when it has not, could not reach its model, or failed on a candidate."""
    if not url:
        return []
    with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=30) as resp:
        health = json.load(resp)
    block = health.get("candidate_review") or {}
    if not block.get("at"):
        return [finding("memory_review", "warn", "Memory review has not run", f"review_at {block.get('review_at')}", block)]
    gone = block.get("forgotten") or {}
    forgot = f"{sum(gone.values())} forgotten ({gone.get('duplicate', 0)} duplicate, {gone.get('session-state', 0)} session state)"
    summary = f"Memory review: {forgot}, {health.get('candidates')} candidates left for agents"
    age_h = (now - dt.datetime.fromisoformat(block["at"])).total_seconds() / 3600
    if block.get("error"):
        return [finding("memory_review", "warn", f"Memory review: {block['error']}", summary, block)]
    if age_h > MEMORY_REVIEW_MAX_AGE_H:
        return [finding("memory_review", "warn", f"Memory review last ran {age_h:.0f} h ago", summary, block)]
    if block.get("failed"):
        return [finding("memory_review", "warn", f"Memory review: {block['failed']} candidates failed", summary, block)]
    return [finding("memory_review", "info", summary, "", block)]


COLLECTOR_AT = dt.time(16, 20)
COLLECTOR_WINDOW = dt.timedelta(hours=3)
COLLECTOR_FAILED_MAX = 0.05


def collector_url(options: dict) -> str:
    """The options collector; absent or empty turns the check off."""
    return str(options.get("collector_url") or "").strip()


def collector_due(now: dt.datetime) -> dt.datetime:
    """The latest weekday 16:20 America/New_York whose 3-hour window has closed by `now`, in UTC."""
    ny = ZoneInfo("America/New_York")
    day = now.astimezone(ny).date()
    while True:
        at = dt.datetime.combine(day, COLLECTOR_AT, tzinfo=ny)
        if day.weekday() < 5 and at + COLLECTOR_WINDOW <= now:
            return at.astimezone(dt.UTC)
        day -= dt.timedelta(days=1)


def _run_start(run: dict) -> dt.datetime:
    return dt.datetime.fromisoformat(run["started_at"]).astimezone(dt.UTC)


COLLECTING = "collecting from Cboe"


def _collection_state(url: str) -> tuple[str | None, str]:
    """The collector's `/status` `collection`: ("disabled", reason), ("on", ""), or (None, why it is unknown)."""
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/status", timeout=30) as resp:
            collection = json.load(resp).get("collection")
    except (OSError, ValueError, AttributeError) as err:
        return None, f"{url}/status: {type(err).__name__}: {err}"
    if collection == COLLECTING:
        return "on", ""
    if isinstance(collection, str) and (collection == "disabled" or collection.startswith("disabled:")):
        return "disabled", collection.removeprefix("disabled").removeprefix(":").strip()
    return None, f"{url}/status collection is {collection!r}"


def options_collector(url: str, now: dt.datetime) -> list[dict]:
    """The nightly options collector's weekday run, from its `/runs`, once its `/status` `collection` says it
    is collecting. Disabled is a known state: info with the reason, no run expected. An unreadable or unknown
    state is a warning of its own. Warn when the most recent due run is missing, aborted or failed on more than
    5% of the symbols it tried, or the runs cannot be read. A holiday run that only deduplicated is a good run.
    A day before the collector's first run is not due."""
    if not url:
        return []
    state, why = _collection_state(url)
    if state is None:
        return [finding("options_collector", "warn", "Options collector: collector state unknown", why, None)]
    if state == "disabled":
        return [finding("options_collector", "info", "Options collector: collection disabled", why, None)]
    due = collector_due(now)
    day = due.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/runs", timeout=30) as resp:
            runs = json.load(resp)
        runs = [r for r in runs if isinstance(r, dict) and r.get("started_at")]
    except (OSError, ValueError) as err:
        return [finding("options_collector", "warn", f"Options collector: could not look ({type(err).__name__})", f"{url}/runs for {day}: {err}", None)]
    starts = [_run_start(r) for r in runs]
    if not starts or min(starts) > due + COLLECTOR_WINDOW:
        since = min(starts).strftime("%Y-%m-%d %H:%M UTC") if starts else "no run yet"
        return [finding("options_collector", "info", f"Options collector: nothing due for {day} (collecting since {since})", "", None)]
    kept = [r for r, s in zip(runs, starts, strict=True) if r.get("kind") != "manual"]
    inside = [r for r in kept if due <= _run_start(r) <= due + COLLECTOR_WINDOW]
    if not inside:
        later = [r for r in kept if _run_start(r) > due + COLLECTOR_WINDOW]
        detail = f"no run started between {due:%H:%M} and {(due + COLLECTOR_WINDOW):%H:%M} UTC"
        if later:
            detail += f"; the next, a {later[0].get('kind')} run, started {later[0]['started_at']}"
        return [finding("options_collector", "warn", f"Options collector: no run for {day}", detail, {"due": due.isoformat()})]
    run = inside[-1]
    attempted = int(run.get("symbols") or 0) - int(run.get("not_attempted") or 0)
    failed = int(run.get("failed") or 0)
    summary = f"{run.get('symbols')} symbols, {run.get('written')} written, {run.get('deduped')} deduped, {failed} failed, {run.get('not_attempted')} not attempted"
    sample = ", ".join((run.get("failed_symbols") or [])[:10])
    if run.get("aborted"):
        return [finding("options_collector", "warn", f"Options collector: run for {day} aborted", f"{summary}; {run.get('note')}; failed {sample}", run)]
    if attempted <= 0 or failed > COLLECTOR_FAILED_MAX * attempted:
        return [finding("options_collector", "warn", f"Options collector: {failed} of {attempted} symbols failed for {day}", f"{summary}; failed {sample}", run)]
    return [finding("options_collector", "info", f"Options collector: {day} run ok", summary, run)]


def run_all(api: Api, options: dict, state: dict, now: dt.datetime) -> tuple[list[dict], dict]:
    """Every check, each failure of a check becoming its own finding rather than stopping the run."""
    findings: list[dict] = []
    new_state = dict(state)

    def guard(name, fn, *args):
        try:
            return fn(*args)
        except Exception as err:  # a check that cannot read is a finding about the check
            return [finding(name, "warn", f"check {name} failed: {type(err).__name__}: {err}", "", None)]

    findings += guard("core_version", core_version, api)
    findings += guard("addon_updates", addon_updates, api)
    findings += guard("supervisor_issues", supervisor_issues, api)
    findings += guard("backup_age", backup_age, api, int(options.get("backup_max_age_days") or 7), now)
    findings += guard("disk", disk, api, int(options.get("disk_warn_percent") or 85))
    try:
        previous = set(state.get("unavailable") or []) if state.get("unavailable") is not None else None
        out, current = unavailable_entities(api, previous, int(options.get("unavailable_warn_delta") or 25))
        findings += out
        new_state["unavailable"] = sorted(current)
    except Exception as err:
        findings.append(finding("unavailable_entities", "warn", f"check unavailable_entities failed: {type(err).__name__}: {err}"))
    for name, fn in (("device_health", device_health), ("broken_refs", broken_refs), ("harness_regressions", harness_regressions), ("monitors", monitors)):
        try:
            out, current = fn(api, state.get(name))
            findings += out
            new_state[name] = current
        except Exception as err:  # state kept as it was, so the next run still compares against a real one
            findings.append(finding(name, "warn", f"check {name} failed: {type(err).__name__}: {err}"))
    findings += guard("core_log_errors", core_log_errors, api, int(options.get("log_lines") or 500))
    key = str(options.get("kuma_api_key") or "")
    ignore = frozenset(n for n in options.get("kuma_ignore") or [] if n)
    kuma, unread = "", None
    if key:
        try:
            kuma = kuma_url(options, installed_addons(api))
        except Exception as err:
            unread = err
    if unread is not None:
        findings.append(finding("kuma_down", "warn", f"check kuma_down failed: {type(unread).__name__}: {unread}"))
    else:
        findings += guard("kuma_down", kuma_down, kuma, key, ignore)
    memory, collector = memory_url(options), collector_url(options)
    findings += guard("memory_review", memory_review, memory, now)
    findings += guard("options_collector", options_collector, collector, now)
    try:
        out, new_state["gpu_driver"] = gpu_driver.check(options, state.get("gpu_driver"))
        findings += out
    except Exception as err:  # state kept as it was, so a filed card is not filed twice
        findings.append(finding("gpu_driver", "warn", f"check gpu_driver failed: {type(err).__name__}: {err}"))
    new_state["optional"] = {
        "uptime_kuma": (f"on, {kuma}" if kuma else "kuma_api_key set, no kuma_url") if key else "off",
        "agent_memory": "on" if memory else "off",
        "options_collector": "on" if collector else "off",
        "gpu_driver": ("on, cards filed" if all(gpu_driver.console(options)) else "on, no cards (set console_url and console_token)") if gpu_driver.driver_url(options) else "off",
    }
    return findings, new_state
