"""Serve the Loops page with invented data, for the README screenshots.

    python tools/preview_server.py [port]

Open http://127.0.0.1:<port>/ (default 8099). Every name, entity and number is made up.
"""

import json
import random
import sys
from datetime import date, datetime, timedelta, UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


NOW = datetime.now(UTC).replace(microsecond=0)
RNG = random.Random(7)


def _stamp(days_ago: int, hour: int = 3, minute: int = 30) -> str:
    t = (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=minute, second=4)
    return t.isoformat().replace("+00:00", "Z")


def _history() -> list[dict]:
    rows = []
    for i in range(45, 0, -1):
        action = RNG.choice([0, 0, 0, 1, 1, 2])
        warn = RNG.randint(1, 5)
        info = RNG.randint(2, 6)
        rows.append(
            {
                "ran_at": _stamp(i),
                "seconds": round(RNG.uniform(11, 19), 1),
                "counts": {"action": action, "warn": warn, "info": info},
                "overrides": RNG.randint(0, 6),
            }
        )
    return rows


FINDINGS = [
    ("action", "Smoke detector offline", "safety_devices", "Hallway smoke detector has been unavailable for 3 hours."),
    ("action", "Front door lock offline", "safety_devices", "The front door lock has not reported since 21:12."),
    ("warn", "Backup is 9 days old", "backups", "The newest backup holding Home Assistant is 9 days old; the limit is 7."),
    ("warn", "Disk at 87 percent", "disk", "The host disk is 87 percent full; the warning threshold is 85."),
    ("warn", "3 low batteries", "batteries", "Garage sensor 12 percent, shed sensor 14 percent, hall remote 9 percent."),
    ("warn", "Automation references a missing entity", "automations", "Evening lights uses light.porch_old, which no longer exists."),
    ("info", "2 updates available", "updates", "Core 2026.12.1 and one add-on can be updated."),
    ("info", "12 entities unavailable", "unavailable", "Eleven fewer than the last run."),
    ("info", "Core log: 4 errors", "core_log", "Four ERROR lines in the last 500, all from one integration."),
]


def _findings() -> dict:
    counts = {"action": 0, "warn": 0, "info": 0}
    for sev, *_ in FINDINGS:
        counts[sev] += 1
    return {
        "ran_at": _stamp(0),
        "seconds": 14.2,
        "counts": counts,
        "overrides": 8,
        "runs_undone": 5,
        "automations_fired": 412,
        "optional": {"uptime_kuma": "off", "unifi_network": "off", "hvac_per_degree_day": "on", "backup_sweep": "off"},
        "findings": [{"severity": s, "title": t, "check": c, "detail": d} for s, t, c, d in FINDINGS],
    }


def _ranking() -> list[dict]:
    names = ["Evening lights", "Night thermostat", "Garage door close", "Porch light off", "Blinds morning", "Vacuum start", "Fan auto"]
    rows = []
    for i, name in enumerate(names):
        undone = 14 - i * 2
        rows.append(
            {
                "name": name,
                "runs_undone": undone,
                "overrides": undone + 1,
                "fired": 120 + i * 17,
                "entities": {f"light.example_{i}": undone},
                "last": _stamp(i + 1, 19, 12),
            }
        )
    return rows


def _controller() -> dict:
    zones = ["Upstairs", "Downstairs"]
    weeks, days = [], []
    start = date.today() - timedelta(days=84)
    for w in range(12):
        first = start + timedelta(days=7 * w)
        last = first + timedelta(days=6)
        weeks.append(
            {
                "week": f"W{w + 1:02d}",
                "first": first.isoformat(),
                "last": last.isoformat(),
                "arms": ["baseline"],
                "zones": {
                    z: {
                        "kwh_per_cdd": round(1.6 + 0.3 * k + RNG.uniform(-0.2, 0.2), 2),
                        "kwh": round(RNG.uniform(60, 90), 1),
                        "cdd65": round(RNG.uniform(30, 50), 1),
                        "days_counted": 7,
                    }
                    for k, z in enumerate(zones)
                },
            }
        )
    for d in range(60, 0, -1):
        day = date.today() - timedelta(days=d)
        cdd = round(RNG.uniform(2, 16), 1)
        days.append(
            {
                "date": day.isoformat(),
                "arm": "baseline",
                "cdd65": cdd,
                "eligible": d % 9 != 0,
                "reason": "counted" if d % 9 else "weekend away",
                "zones": {z: {"kwh": round(cdd * (1.5 + 0.4 * k) + RNG.uniform(-1, 1), 1), "complete": True} for k, z in enumerate(zones)},
            }
        )
    return {"weeks": weeks, "days": days}


def _actions() -> dict:
    return {
        "connected_since": _stamp(11, 8, 0),
        "today": {"actions": 6, "stream": 1840},
        "gaps": [{"from": _stamp(6, 2, 10), "to": _stamp(6, 2, 40), "reason": "Home Assistant restarted"}],
        "score": {
            "complete_days": 9,
            "needed_days": 14,
            "actions": 131,
            "provisional": True,
            "test_actions": 38,
            "hour_bucket": {"reproduced": 21, "of": 38, "false_positives": 3},
            "oracle_most_frequent": {"reproduced": 14},
        },
    }


DATA = {
    "latest": _findings(),
    "history": _history(),
    "overrides": _ranking(),
    "controller": _controller(),
    "actions": _actions(),
    "schedule": {"run_at": "03:30", "missed": [], "clock": None},
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0].lstrip("/") or "page"
        base = Path(__file__).resolve().parent.parent / "loops"
        if path.startswith("api/") and path.endswith(".json"):
            body, kind = json.dumps(DATA[path[4:-5]]).encode(), "application/json"
        else:
            file = base / ("panel.html" if path == "page" else path)
            if not file.is_file() or base not in file.resolve().parents:
                self.send_error(404)
                return
            kind = {".css": "text/css", ".js": "text/javascript"}.get(file.suffix, "text/html")
            body = file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
