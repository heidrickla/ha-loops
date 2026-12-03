"""The check suite and the override corpus against a fake Supervisor; the server end to end."""

from __future__ import annotations

import ast
import collections
import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import tempfile
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "loops"))
import checks
import overrides as ov
import server as srv

NOW = dt.datetime(2026, 9, 20, 3, 30, tzinfo=dt.UTC)
T0 = "2026-09-19T10:00:00+00:00"
T1 = "2026-09-19T10:01:00+00:00"
T2 = "2026-09-19T10:20:00+00:00"

LOGBOOK = [
    {"when": T0, "entity_id": "light.hall", "state": "on", "context_domain": "automation", "context_entity_id": "automation.hall_motion", "context_entity_id_name": "Hall motion"},
    {"when": T1, "entity_id": "light.hall", "state": "off", "context_user_id": "afe0089f638c474293cfc56280e435f1", "context_domain": "light"},
    {"when": T2, "entity_id": "light.hall", "state": "off", "context_user_id": "afe0089f638c474293cfc56280e435f1"},
    {"when": T0, "entity_id": "automation.hall_motion", "domain": "automation", "name": "Hall motion", "state": None, "message": "triggered"},
    {"when": T0, "entity_id": "switch.fan", "state": "on", "context_domain": "automation", "context_entity_id": "automation.fan"},
]

SUPERVISOR = {
    "/core/info": {"version": "2026.9.1", "version_latest": "2026.9.2", "update_available": True},
    "/supervisor/info": {
        "version": "2026.10.5",
        "addons": [
            {"name": "Vaultwarden", "slug": "a0d7b954_bitwarden", "version": "0.28.2", "version_latest": "0.28.3", "update_available": True, "state": "started"},
            {"name": "SSH", "slug": "core_ssh", "update_available": False, "state": "started"},
        ],
    },
    "/network/info": {"interfaces": [{"interface": "end0", "primary": True, "ipv4": {"gateway": "127.0.0.1"}}]},
    "/resolution/info": {
        "issues": [
            {"type": "free_space", "context": "system", "reference": None, "uuid": "u1"},
            {"type": "no_current_backup", "context": "system", "reference": None, "uuid": "u2"},
        ],
        "unhealthy": [],
        "unsupported": ["os_agent"],
    },
    "/backups/info": {
        "backups": [
            {"date": "2026-09-01T00:00:00.000000+00:00", "type": "full", "content": {"homeassistant": True}},
            {"date": "2026-09-10T02:00:00.000000+00:00", "type": "partial", "content": {"homeassistant": True}},
            # newer, but one add-on only: no restore point for Home Assistant
            {"date": "2026-09-19T02:00:00.000000+00:00", "type": "partial", "content": {"homeassistant": False, "addons": ["local_loops"]}},
        ]
    },
    "/host/info": {"disk_used": 44.0, "disk_total": 50.0},
    "/core/api/states": [{"entity_id": "light.a", "state": "on"}, {"entity_id": "sensor.b", "state": "unavailable"}, {"entity_id": "sensor.c", "state": "unknown"}],
    "/core/api/config": {"time_zone": "America/Chicago"},
}
CORE_LOG = "2026-09-19 03:12:01.123 ERROR (Thread-7) [pychromecast.socket_client] Failed\n2026-09-19 03:12:02.000 WARNING (MainThread) [homeassistant.components.zha] slow\n2026-09-19 03:12:03.000 INFO (MainThread) [homeassistant.setup] fine\n"


class FakeSupervisor(BaseHTTPRequestHandler):
    posted: ClassVar[list] = []
    paths: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        FakeSupervisor.paths.append(path)
        if self.headers.get("Authorization") != "Bearer test-token":
            self.send_response(401)
            self.end_headers()
            return
        if path == "/core/logs":
            body, ctype = CORE_LOG.encode(), "text/plain"
        elif path.startswith("/core/api/logbook/"):
            body, ctype = json.dumps(LOGBOOK).encode(), "application/json"
        elif path in SUPERVISOR and SUPERVISOR[path] is None:  # Core not answering behind the Supervisor's proxy
            self.send_response(502)
            self.end_headers()
            return
        elif path in SUPERVISOR:
            doc = SUPERVISOR[path]
            body, ctype = json.dumps(doc if path.startswith("/core/api") else {"result": "ok", "data": doc}).encode(), "application/json"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        FakeSupervisor.posted.append((self.path, json.loads(self.rfile.read(length) or b"{}")))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"[]")


def options(**extra) -> dict:
    return {
        "run_at": "03:30",
        "notify_target": "mobile_app_test",
        "override_window_s": 300,
        "backup_max_age_days": 7,
        "disk_warn_percent": 85,
        "unavailable_warn_delta": 1,
        "log_lines": 500,
        **extra,
    }


def test_checks_find_each_planted_problem(supervisor):
    api = checks.Api("test-token", base=supervisor)
    findings, state = checks.run_all(api, options(), {}, NOW)
    by_check = {}
    for f in findings:
        by_check.setdefault(f["check"], []).append(f)
    assert by_check["core_version"][0]["value"] == "2026.9.2"
    assert by_check["addon_updates"][0]["value"] == "a0d7b954_bitwarden" and len(by_check["addon_updates"]) == 1
    severity = {f["value"]: f["severity"] for f in by_check["supervisor_issues"]}
    assert severity == {"u1": "action", "u2": "info", "os_agent": "warn"}
    assert by_check["backup_age"][0]["severity"] == "action" and by_check["backup_age"][0]["value"] == 10.1
    assert by_check["disk"][0]["value"] == 88.0
    assert by_check["unavailable_entities"][0]["value"] == 2 and state["unavailable"] == ["sensor.b", "sensor.c"]
    assert by_check["core_log_errors"][0]["value"] == {"ERROR": 1, "WARNING": 1}
    assert "kuma_down" not in by_check  # not configured, not a finding


def test_signature_folds_the_varying_parts():
    a = checks.signature("ERROR", "x.y", "Timeout after 30.5 s talking to 192.168.1.2:8080 for 'kitchen'")
    b = checks.signature("ERROR", "x.y", "Timeout after 12 s talking to 192.168.1.9:80 for 'hall'")
    assert a == b == "ERROR x.y: Timeout after <n> s talking to <ip> for <s>"
    assert checks.signature("ERROR", "x.y", "Other failure") != a


def test_snapshot_reads_unavailable_and_log_signatures(supervisor):
    snap = checks.snapshot(checks.Api("test-token", base=supervisor))
    assert snap["entities"] == 3
    assert snap["unavailable"] == ["sensor.b", "sensor.c"]
    assert snap["log_signatures"] == {
        "ERROR pychromecast.socket_client: Failed": 1,
        "WARNING homeassistant.components.zha: slow": 1,
    }


def test_snapshot_counts_what_core_logged_while_it_stopped(supervisor, monkeypatch):
    log = "\n".join(
        [
            # A run: the config-check warning 20 s before the stop, a poll racing the closed session.
            "2026-10-01 08:37:59.623 WARNING (SyncWorker_6) [homeassistant.loader] custom integration x",
            "2026-10-01 08:38:18.398 ERROR (MainThread) [homeassistant.components.unifi] Unexpected error fetching UniFi TrafficRules data",
            "Traceback (most recent call last):",
            "RuntimeError: Session is closed",
            "s6-rc: info: service legacy-services: stopping",
            "[13:38:22] INFO: Home Assistant Core finish process exit code 0",
            # The next run logs the same error while running: that one is not the stop's.
            "2026-10-01 08:38:27.179 WARNING (SyncWorker_0) [homeassistant.loader] custom integration x",
            "2026-10-01 09:00:00.000 ERROR (MainThread) [homeassistant.components.unifi] Unexpected error fetching UniFi TrafficRules data",
            "",
        ]
    )
    monkeypatch.setattr(sys.modules[__name__], "CORE_LOG", log)
    snap = checks.snapshot(checks.Api("test-token", base=supervisor))
    unifi = "ERROR homeassistant.components.unifi: Unexpected error fetching UniFi TrafficRules data"
    loader = "WARNING homeassistant.loader: custom integration x"
    assert snap["log_signatures"][unifi] == 2
    assert snap["stop_signatures"] == {unifi: 1}
    assert snap["log_signatures"][loader] == 2


def test_each_stop_counts_its_own_last_seconds(supervisor, monkeypatch):
    """Which occurrence is counted, not only how many: each signature differs."""
    log = "\n".join(
        [
            "2026-10-01 08:38:18.398 ERROR (MainThread) [first.stop] closing",
            # The marker in colour, then a second with no run between them.
            "\x1b[32m[13:38:22] INFO: Home Assistant Core finish process exit code 0\x1b[0m",
            "[13:38:23] INFO: Home Assistant Core finish process exit code 0",
            "2026-10-01 08:39:00.000 ERROR (MainThread) [while.running] poll failed",
            "2026-10-01 09:00:00.000 ERROR (MainThread) [second.stop] closing",
            "[14:00:01] INFO: Home Assistant Core finish process exit code 0",
            "2026-10-01 09:00:30.000 ERROR (MainThread) [after.restart] not ready",
            "",
        ]
    )
    monkeypatch.setattr(sys.modules[__name__], "CORE_LOG", log)
    snap = checks.snapshot(checks.Api("test-token", base=supervisor))
    assert snap["stop_signatures"] == {
        "ERROR first.stop: closing": 1,
        "ERROR second.stop: closing": 1,
    }
    assert len(snap["log_signatures"]) == 4


def test_a_log_with_no_exit_marker_has_no_stop_signatures(supervisor):
    snap = checks.snapshot(checks.Api("test-token", base=supervisor))
    assert snap["stop_signatures"] == {}


def test_unavailable_delta_uses_the_previous_run(supervisor):
    api = checks.Api("test-token", base=supervisor)
    findings, _ = checks.run_all(api, options(), {"unavailable": ["sensor.b"]}, NOW)
    f = next(x for x in findings if x["check"] == "unavailable_entities")
    assert f["severity"] == "warn" and "sensor.c" in f["detail"] and f["value"] == 2
    findings, _ = checks.run_all(api, options(unavailable_warn_delta=5), {"unavailable": ["sensor.b"]}, NOW)
    f = next(x for x in findings if x["check"] == "unavailable_entities")
    assert f["severity"] == "info" and f["value"] == 1


def test_a_failing_check_is_a_finding_not_a_crash(supervisor):
    api = checks.Api("wrong-token", base=supervisor)
    findings, _ = checks.run_all(api, options(), {}, NOW)
    assert findings and all("failed" in f["title"] for f in findings)


class StatesApi:
    """core() from a dict of paths and get("/supervisor/info") from a list of add-on names, without HTTP."""

    def __init__(self, docs: dict, addons: tuple = ("Loops",)):
        self.docs = docs
        self.addons = addons

    def core(self, path: str):
        value = self.docs[path]
        if isinstance(value, Exception):
            raise value
        return value

    def get(self, path: str):
        assert path == "/supervisor/info"
        return {"addons": [{"name": n} for n in self.addons]}


HEALTH_STATES = [
    {"entity_id": "binary_sensor.kitchen_leak", "state": "unavailable", "attributes": {"device_class": "moisture"}},
    {"entity_id": "lock.front_door", "state": "unavailable", "attributes": {}},
    {"entity_id": "media_player.tv", "state": "unavailable", "attributes": {}},
    {"entity_id": "sensor.garage_door_battery", "state": "0", "attributes": {}},
    {"entity_id": "sensor.remote_battery", "state": "55", "attributes": {"device_class": "battery"}},
    {"entity_id": "sensor.flaky_battery", "state": "unknown", "attributes": {"device_class": "battery"}},
    {"entity_id": "update.room_summary_card_update", "state": "on", "attributes": {"title": "Room Summary Card", "latest_version": "2.4.0"}},
    {"entity_id": "update.home_assistant_core_update", "state": "on", "attributes": {"latest_version": "2026.10.0"}},
    {"entity_id": "update.vaultwarden_update", "state": "on", "attributes": {"entity_picture": "/api/hassio/addons/a0d7b954_bitwarden/icon"}},
    {"entity_id": "update.zha_fw", "state": "off", "attributes": {}},
    {"entity_id": "update.loops_update", "state": "on", "attributes": {"title": "Loops", "latest_version": "0.3.0"}},
]


def test_device_health_reports_only_whats_new():
    api = StatesApi({"/states": HEALTH_STATES})
    first, state = checks.device_health(api, None)
    by = {f["check"]: f for f in first}
    assert by["safety_devices"]["value"] == ["binary_sensor.kitchen_leak", "lock.front_door"] and by["safety_devices"]["severity"] == "action"
    assert by["battery_low"]["value"] == ["sensor.garage_door_battery"] and "first run" in by["battery_low"]["title"]
    # core and add-on updates are core_version's and addon_updates' findings, not this one's
    assert by["pending_updates"]["value"] == ["update.room_summary_card_update"]
    again, _ = checks.device_health(api, state)
    assert again == []
    newer = [dict(s) for s in HEALTH_STATES]
    newer[6] = {**newer[6], "attributes": {"title": "Room Summary Card", "latest_version": "2.5.0"}}
    changed, _ = checks.device_health(StatesApi({"/states": newer}), state)
    assert [f["check"] for f in changed] == ["pending_updates"] and "2.5.0" in changed[0]["detail"]


TRACKER_ATTRS = {"device_class": "problem", "version_regressed": False, "window_regressed": False, "regressed_tasks": []}
HARNESS_STATES = [
    {"entity_id": "binary_sensor.codex_harness_regressed", "state": "off", "attributes": TRACKER_ATTRS},
    {
        "entity_id": "binary_sensor.claude_code_harness_regressed",
        "state": "on",
        "attributes": {**TRACKER_ATTRS, "window_regressed": True, "regressed_tasks": ["hook-build", "ha-repairs"]},
    },
    # on, but not the tracker's: no window_regressed attribute
    {"entity_id": "binary_sensor.other_harness_regressed", "state": "on", "attributes": {"device_class": "problem", "version_regressed": True}},
]


def test_harness_regressions_report_the_trackers_sensors_when_newly_on():
    first, state = checks.harness_regressions(StatesApi({"/states": HARNESS_STATES}), None)
    assert [f["value"] for f in first] == [["binary_sensor.claude_code_harness_regressed"]]
    assert first[0]["severity"] == "warn" and "window; tasks ha-repairs, hook-build" in first[0]["detail"]
    # The same regression the next night is not news.
    again, _ = checks.harness_regressions(StatesApi({"/states": HARNESS_STATES}), state)
    assert again == []
    # A second gate firing is.
    worse = [dict(s) for s in HARNESS_STATES]
    worse[1] = {**worse[1], "attributes": {**worse[1]["attributes"], "version_regressed": True}}
    changed, _ = checks.harness_regressions(StatesApi({"/states": worse}), state)
    assert changed and "version; window" in changed[0]["detail"]


def test_run_all_carries_the_harness_state_between_runs(supervisor):
    api = checks.Api("test-token", base=supervisor)
    _, state = checks.run_all(api, options(), {}, NOW)
    assert state["harness_regressions"] == {}


def test_device_health_with_an_empty_previous_state_is_not_a_first_run():
    out, _ = checks.device_health(StatesApi({"/states": HEALTH_STATES}), {})
    assert out and not any("first run" in f["title"] for f in out)


def test_broken_refs_names_entities_that_do_not_exist():
    states = [
        {"entity_id": "automation.arrive", "state": "on", "attributes": {"id": "1665"}},
        {"entity_id": "automation.yaml_only", "state": "on", "attributes": {}},
        {"entity_id": "script.goodnight", "state": "off", "attributes": {}},
        {"entity_id": "lock.front_door", "state": "locked", "attributes": {}},
    ]
    docs = {
        "/states": states,
        "/config/automation/config/1665": {"triggers": [{"entity_id": "device_tracker.gone_phone"}], "actions": [{"action": "lock.unlock", "target": {"entity_id": "lock.front_door"}}]},
        "/config/script/config/goodnight": {"sequence": [{"action": "light.turn_off", "target": {"entity_id": "light.retired_lamp"}}]},
    }
    out, broken = checks.broken_refs(StatesApi(docs), None)
    assert broken == ["device_tracker.gone_phone", "light.retired_lamp"]
    assert out[0]["severity"] == "warn" and out[0]["value"] == broken
    assert checks.broken_refs(StatesApi(docs), broken)[0] == []


def test_broken_refs_ignores_a_template_method_call_on_a_variable():
    docs = {
        "/states": [{"entity_id": "automation.door_log", "attributes": {"id": "d1"}}, {"entity_id": "lock.front_door", "state": "locked"}],
        "/config/automation/config/d1": {"actions": [{"data": {"file": "door_events/{{ lock.split('.')[1] }}.log", "entity_id": "lock.front_door"}}]},
    }
    assert checks.broken_refs(StatesApi(docs), None) == ([], [])


def test_broken_refs_that_read_nothing_is_a_failure_not_a_clean_result():
    no_ids = {"/states": [{"entity_id": "automation.yaml_only", "state": "on", "attributes": {}}]}
    with pytest.raises(RuntimeError, match="read 0"):
        checks.broken_refs(StatesApi(no_ids), None)
    no_refs = {"/states": [{"entity_id": "script.noop", "state": "off", "attributes": {}}], "/config/script/config/noop": {"sequence": [{"delay": 1}]}}
    with pytest.raises(RuntimeError, match="found 0"):
        checks.broken_refs(StatesApi(no_refs), None)
    assert checks.broken_refs(StatesApi({"/states": [{"entity_id": "light.a", "state": "on"}]}), None) == ([], [])


def config_error(status: int, message: str) -> urllib.error.HTTPError:
    body = json.dumps({"message": message}).encode()
    return urllib.error.HTTPError("http://core/config", status, "error", {}, io.BytesIO(body))


def test_broken_refs_skips_yaml_only_automation_and_scans_remaining_configs():
    docs = {
        "/states": [
            {"entity_id": "automation.yaml_only", "attributes": {"id": "yaml-id"}},
            {"entity_id": "script.goodnight", "attributes": {}},
        ],
        "/config/automation/config/yaml-id": config_error(404, "Not found"),
        "/config/script/config/goodnight": {"sequence": [{"entity_id": "light.retired_lamp"}]},
    }
    out, broken = checks.broken_refs(StatesApi(docs), None)
    assert broken == ["light.retired_lamp"]
    assert any("automation.yaml_only" in f["detail"] and "skipped 1" in f["detail"].lower() for f in out)
    assert all(f["severity"] == "info" for f in out if "not UI-managed" in f["title"])
    assert any(f["value"] == broken for f in out)


def test_broken_refs_names_one_unreadable_config_and_continues():
    docs = {
        "/states": [
            {"entity_id": "automation.bad", "attributes": {"id": "bad"}},
            {"entity_id": "script.goodnight", "attributes": {}},
        ],
        "/config/automation/config/bad": config_error(500, "Secrets not supported in this YAML file"),
        "/config/script/config/goodnight": {"sequence": [{"entity_id": "light.retired_lamp"}]},
    }
    out, broken = checks.broken_refs(StatesApi(docs), None)
    assert broken == ["light.retired_lamp"]
    assert any("automation.bad" in f["title"] and "500" in f["title"] and "Secrets not supported" in f["title"] for f in out)
    assert any(f["value"] == broken for f in out)


@pytest.mark.parametrize("kind,file", [("automation", "automations.yaml"), ("script", "scripts.yaml")])
def test_broken_refs_groups_the_same_error_when_every_config_read_fails(kind, file):
    states = [{"entity_id": f"{kind}.{n}", "attributes": {"id": n}} for n in ("one", "two")]
    path = f"/config/{kind}/config/"
    docs = {"/states": states, **{path + n: config_error(500, "Secrets not supported in this YAML file") for n in ("one", "two")}}
    out, broken = checks.broken_refs(StatesApi(docs), None)
    assert broken == [] and len(out) == 1
    assert out[0]["severity"] == "warn" and "500" in out[0]["title"] and file in out[0]["title"]
    assert "Secrets not supported" in out[0]["title"]


def test_collector_setup_retries_core_until_it_starts(tmp_path, monkeypatch, caplog):
    class FlakyApi:
        calls = 0

        def core(self, path):
            assert path == "/config"
            self.calls += 1
            if self.calls <= 3:
                raise config_error(502, "Core starting")
            return {"time_zone": "America/Chicago"}

    api = FlakyApi()
    loops = srv.Loops(options(), str(tmp_path), api=api)
    stop = threading.Event()
    waits = []
    original_wait = stop.wait
    stop.wait = lambda seconds: waits.append(seconds) or original_wait(0)
    started = []

    def run(collector, passed_stop, connect, now=None):
        started.append((collector.tz.key, passed_stop, connect))
        stop.set()

    monkeypatch.setattr(srv.col.Collector, "run", run)
    with caplog.at_level("INFO"):
        loops.run_collector(stop)
    assert api.calls == 4 and waits == [10, 20, 40]
    assert started == [("America/Chicago", stop, loops.socket)]
    assert sum("collector setup failed" in r.message for r in caplog.records) == 1
    assert sum("collector setup recovered" in r.message for r in caplog.records) == 1


def test_collector_setup_backoff_is_capped_and_stops(tmp_path):
    class DownApi:
        calls = 0

        def core(self, path):
            self.calls += 1
            raise config_error(502, "Core starting")

    api = DownApi()
    loops = srv.Loops(options(), str(tmp_path), api=api)
    stop = threading.Event()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        if len(waits) == 8:
            stop.set()
        return stop.is_set()

    stop.wait = wait
    loops.run_collector(stop)
    assert waits == [10, 20, 40, 80, 160, 300, 300, 300]
    assert api.calls == 8


def test_down_monitors_leaves_out_ignored_ones():
    metrics = 'monitor_status{monitor_name="Lab SSH",monitor_type="port"} 0\nmonitor_status{monitor_name="NetBox",monitor_type="http"} 0\nmonitor_status{monitor_name="Zabbix",monitor_type="http"} 1\n'
    assert checks.down_monitors(metrics) == ["Lab SSH", "NetBox"]
    assert checks.down_monitors(metrics, frozenset({"Lab SSH"})) == ["NetBox"]


def test_override_detection_and_ranking(tmp_path):
    found = ov.find_overrides(LOGBOOK, 300)
    assert len(found) == 1
    o = found[0]
    assert o["automation"] == "automation.hall_motion" and o["automation_set"] == "on" and o["person_set"] == "off" and o["seconds_later"] == 60.0
    assert ov.find_overrides(LOGBOOK, 30) == []  # outside the window
    corpus = ov.Corpus(str(tmp_path))
    corpus.append(found)
    corpus.add_fires("2026-09-19", ov.automation_fires(LOGBOOK))
    ranking = corpus.ranking(days=36500)
    assert ranking[0]["automation"] == "automation.hall_motion" and ranking[0]["overrides"] == 1 and ranking[0]["fired"] == 1 and ranking[0]["rate"] == 1.0
    assert ranking[0]["runs_undone"] == 1


def test_an_override_is_stored_and_counted_once(tmp_path):
    found = ov.find_overrides(LOGBOOK, 300)
    corpus = ov.Corpus(str(tmp_path))
    # A manual run between nightly ones reads the same day again.
    corpus.append(found)
    corpus.append(found)
    assert (tmp_path / "overrides.jsonl").read_text(encoding="utf-8").count("\n") == 1
    # Copies already on disk from before the fix count once.
    with open(tmp_path / "overrides.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(found[0]) + "\n")
    assert len(corpus.rows()) == 1
    corpus.add_fires("2026-09-19", ov.automation_fires(LOGBOOK))
    assert corpus.ranking(days=36500)[0]["overrides"] == 1


def _override(automation, entity, auto_at, later, base="2026-09-19T20:00:00+00:00"):
    t0 = dt.datetime.fromisoformat(base)
    when = t0 + dt.timedelta(seconds=auto_at + later)
    return {"when": when.isoformat(), "entity_id": entity, "automation": automation, "automation_name": automation, "automation_set": "on", "person_set": "off", "seconds_later": later, "user": "u1"}


def test_one_automation_run_undone_counts_once_whatever_it_changed(tmp_path):
    # One run of the bath automation turned on two lights; the person turned both off a few seconds apart.
    one_run = [_override("automation.bath", "light.vanity", 0, 30), _override("automation.bath", "light.ceiling", 0.4, 33)]
    assert ov.runs_undone(one_run) == 1
    # A later run undone again is a second run.
    assert ov.runs_undone([*one_run, _override("automation.bath", "light.vanity", 600, 20)]) == 2
    # A run whose actions are chained 4 s apart is still one run; a 6 s gap starts another.
    assert ov.runs_undone([_override("automation.bath", f"light.l{i}", 4 * i, 10) for i in range(3)]) == 1
    assert ov.runs_undone([_override("automation.bath", "light.a", 0, 10), _override("automation.bath", "light.b", 6, 10)]) == 2
    # Two automations changing things at the same moment are two runs.
    assert ov.runs_undone([_override("automation.bath", "light.a", 0, 10), _override("automation.hall", "light.b", 0, 10)]) == 2
    # The run time is the automation's change, not the person's: undone 1 s and 200 s later, the same run.
    assert ov.runs_undone([_override("automation.bath", "light.a", 0, 1), _override("automation.bath", "light.b", 0.2, 200)]) == 1
    # A row stored without seconds_later is read at its own time.
    bare = _override("automation.bath", "light.a", 0, 0)
    del bare["seconds_later"]
    assert ov.runs_undone([bare]) == 1 and ov.run_time(bare) == dt.datetime.fromisoformat(bare["when"])
    assert ov.runs_undone([]) == 0

    corpus = ov.Corpus(str(tmp_path))
    corpus.append([*one_run, _override("automation.hall", "light.hall", 100, 15), _override("automation.hall", "light.hall", 900, 15)])
    corpus.add_fires("2026-09-19", collections.Counter({"automation.bath": 4, "automation.hall": 10}))
    ranking = corpus.ranking(days=36500)
    # Ranked by runs undone: the hall's two runs beat the bath's one run with two changes.
    assert [a["automation"] for a in ranking] == ["automation.hall", "automation.bath"]
    bath = ranking[1]
    assert bath["runs_undone"] == 1 and bath["overrides"] == 2 and bath["rate"] == 0.25
    assert bath["entities"] == {"light.vanity": 1, "light.ceiling": 1} and "rows" not in bath
    assert ranking[0]["runs_undone"] == 2 and ranking[0]["rate"] == 0.2


def test_run_once_writes_findings_corpus_and_notifies(supervisor, tmp_path):
    loops = srv.Loops(options(), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    run = loops.run_once()
    assert run["counts"]["action"] >= 2 and run["overrides"] == 1 and run["runs_undone"] == 1
    assert (tmp_path / "findings" / "2026-09-20.json").exists() and (tmp_path / "latest.json").exists()
    assert json.loads((tmp_path / "state.json").read_text())["last_run"] == run["ran_at"]
    assert len(loops.store.history()) == 1
    assert FakeSupervisor.posted and FakeSupervisor.posted[0][0] == "/core/api/services/notify/mobile_app_test"
    assert "1 overrides yesterday" in FakeSupervisor.posted[0][1]["message"]


def test_server_serves_dark_page_and_json(supervisor, tmp_path):
    loops = srv.Loops(options(notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    http = srv.serve(loops, 0, host="127.0.0.1", fixed_peers=("127.0.0.1",))
    base = f"http://127.0.0.1:{http.server_address[1]}"
    try:
        assert urllib.request.urlopen(base + "/healthz").read() == b"ok\n"
        page = urllib.request.urlopen(base + "/")
        html = page.read().decode()
        assert page.headers["Content-Type"] == "text/html; charset=utf-8"
        assert '<html lang="en" data-theme="dark">' in html
        # the shared theme is linked ahead of the page's own styles and served beside it
        assert html.index('href="airgap-theme/theme.css"') < html.index("<style>")
        assert 'src="airgap-theme/theme.js"' in html
        # a text-only toggle: theme.js names the next of dark, light and Home Assistant default in it
        assert "data-theme-toggle>Light theme</button>" in html
        for name, ctype in (("theme.css", "text/css"), ("theme.js", "text/javascript")):
            asset = urllib.request.urlopen(base + "/airgap-theme/" + name)
            assert asset.headers["Content-Type"].startswith(ctype)
            body = asset.read().decode()
            assert body.startswith("/* airgap-theme 1.")
            if name == "theme.css":
                assert '[data-theme="default"]' in body
        # under ingress the page sits below /api/hassio_ingress/<token>/, so an absolute fetch misses
        assert '"api/latest.json"' in html and '"/api/' not in html
        assert json.loads(urllib.request.urlopen(base + "/api/latest.json").read()) is None
        req = urllib.request.Request(base + "/api/run", data=b"{}", method="POST")
        assert json.loads(urllib.request.urlopen(req).read())["overrides"] == 1
        latest = json.loads(urllib.request.urlopen(base + "/api/latest.json").read())
        assert latest["counts"]["action"] >= 2
        assert any(f["title"].startswith("Newest backup") for f in latest["findings"])
        ranking = json.loads(urllib.request.urlopen(base + "/api/overrides.json").read())
        assert ranking[0]["name"] == "Hall motion" and ranking[0]["runs_undone"] == 1
        history = json.loads(urllib.request.urlopen(base + "/api/history.json").read())
        assert len(history) == 1 and history[0]["counts"] == latest["counts"]
    finally:
        http.shutdown()


FAILED_ROW = {
    "entity_id": "automation.hall_motion",
    "name": "Hall motion",
    "unique_id": "1665",
    "last_error_time": "2026-09-19T22:00:00+00:00",
    "error_message": "Template variable error: 'None' has no attribute 'state'",
    "error_step": "action/1",
    "consecutive_failures": 1,
}
LINKED_ROW = {
    "entity_id": "light.office_desk",
    "name": "Office desk",
    "state": "unavailable",
    "device_id": None,
    "unavailable_since": "2026-09-19T20:00:00+00:00",
    "referenced_by": ["automation.office_on", "script.desk"],
}
RADAR_ATTRS = {
    "findings": [
        {"domain": "battery_notes", "breaks_in": "2027.8", "file": "custom_components/battery_notes/coordinator.py", "line": 740},
        {"domain": "envisalink_new", "breaks_in": "2027.8", "file": "custom_components/envisalink_new/sensor.py", "line": 30},
        {"domain": "envisalink_new", "breaks_in": "2026.11", "file": "custom_components/envisalink_new/__init__.py", "line": 12},
    ],
    "schedule": [],
    "broken_now": {},
    "imminent": {"envisalink_new": "2026.11"},
    "index_url": "https://booyaka101.github.io/hass-breakage-radar/index.json",
}
MONITOR_STATES = [
    {"entity_id": "sensor.failed_automations", "state": "1", "attributes": {"automations": [FAILED_ROW]}},
    {"entity_id": "sensor.linked_entities_unavailable", "state": "1", "attributes": {"entities": [LINKED_ROW]}},
    {"entity_id": "sensor.breakage_radar_affected", "state": "2", "attributes": RADAR_ATTRS},
    # an `automations` attribute of another shape is some other sensor's
    {"entity_id": "sensor.other", "state": "3", "attributes": {"automations": [{"entity_id": "automation.x"}]}},
]


def test_monitors_report_each_kind_once_and_a_change_again():
    out, state = checks.monitors(StatesApi({"/states": MONITOR_STATES}), {})
    by = {f["check"]: f for f in out}
    assert by["automation_failures"]["value"] == ["automation.hall_motion"] and "action/1" in by["automation_failures"]["detail"]
    assert by["linked_unavailable"]["value"] == ["light.office_desk"] and "used by 2" in by["linked_unavailable"]["detail"]
    assert by["breakage_imminent"]["severity"] == "warn" and by["breakage_imminent"]["value"] == ["envisalink_new"]
    assert "2026.11" in by["breakage_imminent"]["detail"]
    assert by["breakage_upcoming"]["severity"] == "info" and by["breakage_upcoming"]["value"] == ["battery_notes"]
    assert set(by) == {"automation_failures", "linked_unavailable", "breakage_imminent", "breakage_upcoming"}
    again, _ = checks.monitors(StatesApi({"/states": MONITOR_STATES}), state)
    assert again == []
    moved = [dict(s) for s in MONITOR_STATES]
    moved[0] = {**moved[0], "attributes": {"automations": [{**FAILED_ROW, "error_step": "action/3"}]}}
    changed, _ = checks.monitors(StatesApi({"/states": moved}), state)
    assert [f["check"] for f in changed] == ["automation_failures"] and "action/3" in changed[0]["detail"]


def test_automation_monitor_with_one_of_its_two_sensors_is_a_failure_to_look():
    for i in range(2):
        states = [s for j, s in enumerate(MONITOR_STATES) if j != i]
        with pytest.raises(RuntimeError, match="no sensor found"):
            checks.monitors(StatesApi({"/states": states}), {})


def test_an_integration_never_seen_is_off_and_one_seen_before_and_gone_is_a_failure_to_look():
    radar_only = [MONITOR_STATES[2]]
    out, state = checks.monitors(StatesApi({"/states": radar_only}), None)
    assert {f["check"] for f in out} == {"breakage_imminent", "breakage_upcoming"} and set(state) == {"near", "later"}
    assert checks.monitors(StatesApi({"/states": []}), None) == ([], {}), "neither installed: silent"
    assert checks.monitors(StatesApi({"/states": []}), {}) == ([], {})
    _, seen = checks.monitors(StatesApi({"/states": MONITOR_STATES}), None)
    with pytest.raises(RuntimeError, match="no sensor found for failed automations, linked entities, breakage radar"):
        checks.monitors(StatesApi({"/states": []}), seen)
    with pytest.raises(RuntimeError, match="no sensor found for breakage radar"):
        checks.monitors(StatesApi({"/states": MONITOR_STATES[:2]}), seen)


def test_run_all_is_silent_about_monitors_that_are_not_installed(supervisor):
    api = checks.Api("test-token", base=supervisor)
    findings, state = checks.run_all(api, options(), {}, NOW)
    assert not [f for f in findings if f["check"] == "monitors"] and state["monitors"] == {}


class FakeMemory(BaseHTTPRequestHandler):
    health: ClassVar[dict] = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        out = json.dumps(FakeMemory.health).encode()
        self.send_response(200 if self.path == "/health" else 404)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def memory():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMemory)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


RAN = {"at": "2026-09-20T03:00:40+00:00", "version": "review-v1", "reviewed": 30, "forgotten": {"duplicate": 9, "session-state": 3}, "kept": 18, "failed": 0, "error": None, "review_at": "03:00"}


def test_memory_review_reports_the_nights_run(memory):
    FakeMemory.health = {"candidates": 18, "candidate_review": RAN}
    [f] = checks.memory_review(memory, NOW)
    assert f["severity"] == "info" and f["title"] == "Memory review: 12 forgotten (9 duplicate, 3 session state), 18 candidates left for agents"


def test_memory_review_warns_when_it_did_not_run_cleanly(memory):
    cases = [
        ({"at": None, "review_at": "03:00"}, "Memory review has not run"),
        ({**RAN, "error": "model server unavailable"}, "Memory review: model server unavailable"),
        ({**RAN, "at": "2026-09-18T03:00:40+00:00"}, "Memory review last ran 48 h ago"),
        ({**RAN, "failed": 2}, "Memory review: 2 candidates failed"),
    ]
    for block, title in cases:
        FakeMemory.health = {"candidates": 18, "candidate_review": block}
        [f] = checks.memory_review(memory, NOW)
        assert f["severity"] == "warn" and f["title"] == title, block


def test_memory_review_is_off_when_empty_and_a_finding_when_unreachable(supervisor):
    assert checks.memory_url({}) == "" and checks.memory_url({"memory_url": ""}) == ""
    assert checks.memory_review("", NOW) == []
    api = checks.Api("test-token", base=supervisor)
    findings, _ = checks.run_all(api, options(memory_url="http://127.0.0.1:9"), {}, NOW)
    [f] = [f for f in findings if f["check"] == "memory_review"]
    assert f["severity"] == "warn" and f["title"].startswith("check memory_review failed")


def test_the_memory_review_line_survives_a_busy_night(supervisor, memory, tmp_path):
    FakeMemory.health = {"candidates": 18, "candidate_review": RAN}
    loops = srv.Loops(options(memory_url=memory), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    run = loops.run_once()
    assert run["counts"]["action"] + run["counts"]["warn"] >= 4, "control: the memory line is past the top four"
    assert "- Memory review: 12 forgotten (9 duplicate, 3 session state), 18 candidates left for agents" in FakeSupervisor.posted[-1][1]["message"]


class FakeCollector(BaseHTTPRequestHandler):
    runs: ClassVar[list] = []
    status: ClassVar[object] = {"collection": "collecting from Cboe", "next_run": "2026-09-21T20:20:00Z"}

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = {"/runs": FakeCollector.runs, "/status": FakeCollector.status}.get(self.path)
        out = json.dumps(body).encode()
        self.send_response(200 if self.path in ("/runs", "/status") else 404)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture
def collector():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCollector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def crun(started, kind="scheduled", **kw):
    return {
        "id": started,
        "kind": kind,
        "started_at": started,
        "finished_at": started,
        "symbols": 521,
        "written": 521,
        "deduped": 0,
        "failed": 0,
        "not_attempted": 0,
        "aborted": False,
        "bytes": 1,
        "stored_bytes": 1,
        "failed_symbols": [],
        "note": None,
        **kw,
    }


# NOW is Sunday 2026-09-20 03:30 UTC, Saturday evening in New York: the run due is Friday the 18th, 16:20 EDT.
FRIDAY = "2026-09-18T20:20:00Z"


def test_the_due_run_is_the_latest_weekday_whose_window_closed():
    due = checks.collector_due
    utc = dt.UTC
    assert due(NOW) == dt.datetime(2026, 9, 18, 20, 20, tzinfo=utc)
    assert due(dt.datetime(2026, 9, 22, 3, 30, tzinfo=utc)) == dt.datetime(2026, 9, 21, 20, 20, tzinfo=utc), "Tuesday 03:30 UTC is Monday evening"
    assert due(dt.datetime(2026, 9, 21, 20, 30, tzinfo=utc)) == dt.datetime(2026, 9, 18, 20, 20, tzinfo=utc), "a run still inside its window is not yet due"
    assert due(dt.datetime(2026, 9, 21, 23, 20, tzinfo=utc)) == dt.datetime(2026, 9, 21, 20, 20, tzinfo=utc)
    assert due(dt.datetime(2026, 12, 8, 3, 30, tzinfo=utc)) == dt.datetime(2026, 12, 7, 21, 20, tzinfo=utc), "EST runs at 21:20 UTC"


def test_a_good_run_is_info_and_a_holiday_run_of_only_duplicates_is_too(collector):
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z"), crun("2026-09-18T20:20:02Z")]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "info" and f["title"] == "Options collector: 2026-09-18 run ok"
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z"), crun(FRIDAY, written=0, deduped=521)]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "info" and "521 deduped" in f["detail"]


def test_a_missed_day_warns_and_a_manual_run_does_not_count(collector):
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z"), crun("2026-09-18T20:40:00Z", kind="manual")]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "warn" and f["title"] == "Options collector: no run for 2026-09-18"
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z"), crun("2026-09-19T14:00:00Z", kind="catch-up")]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "warn" and "catch-up run, started 2026-09-19T14:00:00Z" in f["detail"]
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z"), crun("2026-09-18T23:30:00Z")]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "warn", "a run started after the window closed is late"


def test_an_aborted_run_and_more_than_five_percent_failed_warn(collector):
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z"), crun(FRIDAY, aborted=True, written=100, failed=3, not_attempted=418, note="stopped on three consecutive 403")]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "warn" and f["title"] == "Options collector: run for 2026-09-18 aborted"
    FakeCollector.runs = [crun(FRIDAY, written=494, failed=27, failed_symbols=["ABC"])]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "warn" and f["title"] == "Options collector: 27 of 521 symbols failed for 2026-09-18"
    FakeCollector.runs = [crun(FRIDAY, written=495, failed=26)]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "info", "26 of 521 is under 5%"


def test_the_failure_share_is_of_the_symbols_attempted(collector):
    FakeCollector.runs = [crun(FRIDAY, symbols=521, written=20, failed=2, not_attempted=499)]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "warn", "2 of 22 attempted is over 5%"


def test_a_day_before_the_collectors_first_run_is_not_due(collector):
    FakeCollector.runs = [crun("2026-09-19T13:17:25Z", kind="manual", symbols=1)]
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "info" and f["title"] == "Options collector: nothing due for 2026-09-18 (collecting since 2026-09-19 13:17 UTC)"
    FakeCollector.runs = []
    [f] = checks.options_collector(collector, NOW)
    assert f["severity"] == "info" and "no run yet" in f["title"]


def test_an_unreadable_collector_is_could_not_look_and_empty_turns_it_off(supervisor):
    assert checks.collector_url({}) == "" and checks.collector_url({"collector_url": ""}) == ""
    assert checks.options_collector("", NOW) == []
    [f] = checks.options_collector("http://127.0.0.1:9", NOW)
    assert f["severity"] == "warn" and f["title"] == "Options collector: collector state unknown"
    api = checks.Api("test-token", base=supervisor)
    findings, _ = checks.run_all(api, options(collector_url="http://127.0.0.1:9"), {}, NOW)
    assert [f["severity"] for f in findings if f["check"] == "options_collector"] == ["warn"]


def test_a_disabled_collector_is_info_with_its_reason_and_no_missed_run(collector):
    FakeCollector.runs = [crun("2026-09-17T20:20:03Z")]
    FakeCollector.status = {"collection": "disabled: Cboe policy change", "next_run": None}
    try:
        [f] = checks.options_collector(collector, NOW)
    finally:
        FakeCollector.status = {"collection": "collecting from Cboe", "next_run": "2026-09-21T20:20:00Z"}
    assert f["severity"] == "info" and f["title"] == "Options collector: collection disabled"
    assert "Cboe policy change" in f["detail"]


def test_an_unknown_or_missing_collection_state_is_a_warning_of_its_own(collector):
    FakeCollector.runs = [crun(FRIDAY)]
    try:
        for status in ({"collection": "paused"}, {}, {"collection": None}, ["not", "an", "object"]):
            FakeCollector.status = status
            [f] = checks.options_collector(collector, NOW)
            assert f["severity"] == "warn" and f["title"] == "Options collector: collector state unknown", status
    finally:
        FakeCollector.status = {"collection": "collecting from Cboe", "next_run": "2026-09-21T20:20:00Z"}


def test_the_collector_line_survives_a_busy_night(supervisor, memory, collector, tmp_path):
    FakeMemory.health = {"candidates": 18, "candidate_review": RAN}
    FakeCollector.runs = [crun(FRIDAY, aborted=True, note="stopped")]
    loops = srv.Loops(options(memory_url=memory, collector_url=collector), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.run_once()
    assert "- Options collector: run for 2026-09-18 aborted" in FakeSupervisor.posted[-1][1]["message"]


class StatsSocket:
    """Core's websocket for the HVAC statistics: cooling days at 85 F, 0.5 kWh an hour per circuit. NOW is 19 Sep
    local, so the 17th and 18th are the complete days."""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def call(self, kind, **kw):
        import controller as ctl
        from zoneinfo import ZoneInfo

        assert kind == "recorder/statistics_during_period"
        tz = ZoneInfo("America/Chicago")
        hours = [h for d in range(17, 20) for h in ctl.expected_hours(dt.date(2026, 9, d), tz)]
        key = kw["types"][0]
        return {sid: [{"start": h * 1000, key: 85.0 if key == "mean" else 0.5} for h in hours] for sid in kw["statistic_ids"]}


def test_the_nightly_run_measures_hvac_and_scores_the_action_record(supervisor, tmp_path):
    hvac = {"hvac_zones": ["central=sensor.ac,sensor.fu"], "outdoor_temperature": "sensor.out", "controller_from": "2026-09-17"}
    loops = srv.Loops(options(**hvac), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.socket = StatsSocket
    run = loops.run_once()
    hvac_rows = [f for f in run["findings"] if f["check"] == "hvac_per_degree_day"]
    assert hvac_rows and hvac_rows[0]["severity"] == "info" and "2 counting days, 5 needed" in hvac_rows[0]["title"]
    assert len(loops.controller.days()) == 2 and loops.controller.days()[0]["cdd65"] == 20.0
    actions = [f for f in run["findings"] if f["check"] == "manual_actions"]
    assert actions and actions[0]["title"].startswith("manual actions: 0 complete days of 60") and actions[0]["title"].endswith("(provisional)")
    unset = srv.Loops(options(), str(tmp_path / "x"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    unset.socket = StatsSocket
    assert unset.loop7(NOW) == [], "no zones: loop 7 is off and says nothing"
    half = srv.Loops(options(hvac_zones=hvac["hvac_zones"]), str(tmp_path / "y"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    half.socket = StatsSocket
    assert half.loop7(NOW)[0]["title"] == "loop 7 not measuring: hvac_zones and outdoor_temperature are not set"


def test_only_the_supervisor_core_and_named_add_ons_reach_the_api(supervisor, tmp_path):
    loops = srv.Loops(options(notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    http = srv.serve(loops, 0, host="127.0.0.1")  # the real peers: 127.0.0.1 is none of them
    base = f"http://127.0.0.1:{http.server_address[1]}"

    def status(path, data=None):
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, data=data, method="POST" if data is not None else "GET"), timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as err:
            return err.code

    try:
        assert status("/healthz") == 200
        for path in ("/", "/api/latest.json", "/api/snapshot.json", "/api/network.json", "/api/overrides.json"):
            assert status(path) == 403, path
        assert status("/api/run", b"{}") == 403
        assert loops.store.history() == [], "a refused run never ran"
        loops.options = {**loops.options, "api_peers": ["localhost"]}
        assert status("/api/latest.json") == 200
        loops.options = {**loops.options, "api_peers": []}
        assert status("/api/latest.json") == 403
    finally:
        http.shutdown()


def test_a_peer_name_is_resolved_at_each_request():
    seen = []

    def resolve(name):
        seen.append(name)
        if name == "gone":
            raise OSError("no such host")
        return name, [], ["172.30.33.7"]

    assert srv.peer_allowed("172.30.32.2", srv.FIXED_PEERS, [], resolve)
    assert srv.peer_allowed("172.30.33.7", srv.FIXED_PEERS, ["gone", "a0d7b954-ssh"], resolve)
    assert not srv.peer_allowed("172.30.33.8", srv.FIXED_PEERS, ["a0d7b954-ssh"], resolve)
    assert seen == ["gone", "a0d7b954-ssh", "a0d7b954-ssh"]


def ha_zone() -> ZoneInfo:
    """Home Assistant's zone as the fake Core reports it; the process's own zone is whatever the suite runs under."""
    return ZoneInfo(SUPERVISOR["/core/api/config"]["time_zone"])


def local_at(hour: int, minute: int, day: int = 20) -> dt.datetime:
    """The instant, in UTC, whose wall time in Home Assistant's zone is the given one (fold 0 on a clock change)."""
    return dt.datetime(2026, 9, day, hour, minute, tzinfo=ha_zone()).astimezone(dt.UTC)


class Clock:
    def __init__(self, at: dt.datetime):
        self.at = at

    def __call__(self) -> dt.datetime:
        return self.at


@pytest.fixture
def zone(monkeypatch):
    """Set Home Assistant's zone, as the fake Core's /config reports it, for a test; the process zone is not touched."""

    def use(name: str) -> None:
        monkeypatch.setitem(SUPERVISOR, "/core/api/config", {"time_zone": name})

    return use


def scheduled(supervisor, tmp_path, clock: Clock, last_run: dt.datetime | None = None, **extra) -> srv.Loops:
    loops = srv.Loops(options(**{"notify_target": "", **extra}), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=clock)
    if last_run is not None:
        loops.store.save_state({"last_run": last_run.isoformat(timespec="seconds")})
    return loops


def runs_made(loops: srv.Loops) -> int:
    return len(loops.store.history())


def kinds(loops: srv.Loops) -> list[str]:
    return [m["kind"] for m in loops.store.state().get("missed", [])]


def day_of(loops: srv.Loops, key: str | None) -> str | None:
    """A ledger key (a slot's UTC instant) as the local date of its slot."""
    return key if key is None or len(key) == 10 else dt.datetime.fromisoformat(key).astimezone(loops.tz()).date().isoformat()


def key_of(loops: srv.Loops, day: str) -> str:
    return loops.slot_key(loops.slot_at(dt.date.fromisoformat(day)))


def by_day(loops: srv.Loops, state: dict | None = None) -> dict[str, dict]:
    """The ledger by the local date of each slot."""
    state = loops.store.state() if state is None else state
    return {day_of(loops, k): e for k, e in state["slots"].items()}


@pytest.mark.parametrize(("late_min", "runs"), [(0, 1), (9, 1), (10, 1), (11, 0), (600, 0)])
def test_run_starts_only_within_ten_minutes_of_its_slot(supervisor, tmp_path, late_min, runs):
    clock = Clock(local_at(3, 30) + dt.timedelta(minutes=late_min))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    loops.tick()
    assert runs_made(loops) == runs
    missed = loops.store.state().get("missed", [])
    assert len(missed) == 1 - runs
    if not runs:
        assert missed[0]["kind"] == "late" and "skipped" in missed[0]["detail"] and "2026-09-21 03:30" in missed[0]["detail"]
        assert loops.schedule()["missed"] == missed


def test_a_skipped_slot_is_settled_once_and_the_next_slot_runs(supervisor, tmp_path, caplog):
    clock = Clock(local_at(14, 0))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    with caplog.at_level("WARNING", logger="loops"):
        loops.tick()
        loops.tick()  # a second restart the same afternoon
    assert runs_made(loops) == 0 and len(loops.store.state()["missed"]) == 1
    assert sum("skipped" in r.getMessage() for r in caplog.records) == 1
    assert loops.next_slot(clock()) == local_at(3, 30, day=21)
    clock.at = local_at(3, 30, day=21)
    loops.tick()
    assert runs_made(loops) == 1 and len(loops.store.state()["missed"]) == 1


def test_schedule_math(supervisor, tmp_path):
    loops = scheduled(supervisor, tmp_path, Clock(NOW), run_at="03:30")
    assert loops.next_slot(local_at(1, 0)) == local_at(3, 30)
    assert loops.next_slot(local_at(4, 0)) == local_at(3, 30, day=21)
    assert loops.latest_slot(local_at(3, 30)) == local_at(3, 30)
    assert loops.latest_slot(local_at(1, 0)) == local_at(3, 30, day=19)


def test_a_store_that_never_completed_a_run_runs_at_start(supervisor, tmp_path):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(14, 0)))
    loops.tick()
    assert runs_made(loops) == 1 and not kinds(loops)
    loops.tick()
    assert runs_made(loops) == 1  # the first run settled the latest slot, so no skip is recorded either


def test_a_first_run_that_never_finished_covers_the_span_like_any_nightly(supervisor, tmp_path):
    clock = Clock(local_at(14, 0))
    loops = scheduled(supervisor, tmp_path, clock)
    loops.log_run(local_at(13, 50), "first", key_of(loops, "2026-09-20"))
    loops.store.save_state({"running": {"started": local_at(13, 50).isoformat(timespec="seconds"), "slot": key_of(loops, "2026-09-20")}})
    made = runs_spied(loops)
    for at in (local_at(14, 0), local_at(14, 1), local_at(3, 30, day=21), local_at(3, 30, day=22)):
        clock.at = at
        loops.tick()
    # the run that died at start is not retried; it covers the 21st, 13.7 hours later, and the 22nd runs
    assert made == ["2026-09-22"] and kinds(loops) == ["interrupted", "covered"]


def test_a_first_run_that_raises_is_not_retried_every_tick(supervisor, tmp_path, monkeypatch):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(14, 0)))
    calls = []
    monkeypatch.setattr(loops, "loop4", lambda now: calls.append(now) or 1 / 0)
    for _ in range(3):
        with contextlib.suppress(ZeroDivisionError):
            loops.tick()
    assert len(calls) == 1 and kinds(loops) == ["failed"]


def test_a_last_run_in_the_future_does_not_silence_a_slot(supervisor, tmp_path):
    clock = Clock(local_at(3, 30))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=28))
    loops.tick()
    assert runs_made(loops) == 1 and not kinds(loops)


def test_a_manual_run_does_not_settle_a_slot(supervisor, tmp_path):
    clock = Clock(local_at(3, 25))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    loops.run_once()
    clock.at = local_at(3, 30)
    loops.tick()
    assert runs_made(loops) == 2 and not kinds(loops)
    clock.at = local_at(14, 0, day=21)
    loops.run_once()
    loops.tick()  # the 03:30 run of the 21st never happened and is not made up by the manual run
    assert runs_made(loops) == 3 and kinds(loops) == ["late"]


def test_a_run_is_marked_running_until_it_is_saved(supervisor, tmp_path, monkeypatch):
    clock = Clock(local_at(3, 30))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    seen = {}
    real = checks.run_all

    def spy(*args):
        seen["state"] = loops.store.state()
        seen["locked"] = loops.lock.locked()
        return real(*args)

    monkeypatch.setattr(checks, "run_all", spy)
    loops.tick()
    assert seen["state"]["running"] == {"started": clock().isoformat(timespec="seconds"), "slot": key_of(loops, "2026-09-20")} and seen["locked"]
    state = loops.store.state()
    assert "running" not in state and not kinds(loops) and by_day(loops, state)["2026-09-20"]["outcome"] == "ran"


def test_a_run_left_running_is_marked_failed_and_not_resumed(supervisor, tmp_path):
    started = local_at(3, 30)
    clock = Clock(started + dt.timedelta(minutes=6))  # restarted 6 minutes into the slot: inside the grace
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    loops.store.save_state({**loops.store.state(), "running": {"started": started.isoformat(timespec="seconds"), "slot": key_of(loops, "2026-09-20")}})
    loops.tick()
    state = loops.store.state()
    assert runs_made(loops) == 0 and "running" not in state
    failed = state["missed"][0]
    assert failed["kind"] == "interrupted" and failed["at"] == started.isoformat(timespec="seconds") and "did not finish" in failed["detail"]
    clock.at = local_at(3, 30, day=21)
    loops.tick()
    assert runs_made(loops) == 1


@pytest.mark.parametrize("entry", ["tick", "run_once"])
def test_a_run_that_raises_is_on_the_page_at_once(supervisor, tmp_path, monkeypatch, entry):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19))
    monkeypatch.setattr(loops, "loop4", lambda now: (_ for _ in ()).throw(ZeroDivisionError("secret-token-xyz")))
    with pytest.raises(ZeroDivisionError):
        getattr(loops, entry)()
    sched = loops.schedule()
    assert sched["running"] is False and "running" not in loops.store.state()
    failed = sched["missed"][0]
    assert failed["kind"] == "failed" and "ZeroDivisionError" in failed["detail"] and "secret-token-xyz" not in failed["detail"]
    if entry == "tick":
        loops.tick()  # a failed nightly is not resumed
        assert runs_made(loops) == 0 and kinds(loops) == ["failed"]


class Crash(BaseException):
    """A stop that no `except Exception` sees, as a killed process would not be."""


def crash_at_the_commit(loops, monkeypatch):
    """Stop the process after the run record is saved and before the state write that commits it."""
    saved = []
    real_run, real_state = loops.store.save_run, loops.store.save_state

    def save_run(run):
        real_run(run)
        saved.append(run)

    def save_state(state):
        if saved:
            raise Crash
        return real_state(state)

    monkeypatch.setattr(loops.store, "save_run", save_run)
    monkeypatch.setattr(loops.store, "save_state", save_state)


def test_save_run_raising_leaves_nothing_settled(supervisor, tmp_path, monkeypatch):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19))
    monkeypatch.setattr(loops.store, "save_run", lambda run: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        loops.tick()
    state = loops.store.state()
    assert state["last_run"] == local_at(3, 30, day=19).isoformat(timespec="seconds") and "2026-09-20" not in by_day(loops, state) and "running" in state


def test_the_run_record_exists_before_the_state_commit(supervisor, tmp_path, monkeypatch):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19))
    crash_at_the_commit(loops, monkeypatch)
    with pytest.raises(Crash):
        loops.tick()
    assert runs_made(loops) == 1 and (tmp_path / "latest.json").exists()
    state = json.loads((tmp_path / "state.json").read_text())
    assert "2026-09-20" not in by_day(loops, state) and "running" in state
    # the next holder finds the saved record and finishes the commit: not reported unfinished, not repeated
    again = srv.Loops(options(notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=loops.now)
    again.tick()
    state = again.store.state()
    assert not kinds(again) and "running" not in state and runs_made(again) == 1
    assert by_day(loops, state)["2026-09-20"]["outcome"] == "ran" and state["last_run"] == by_day(loops, state)["2026-09-20"]["at"]


def test_a_first_run_whose_commit_was_lost_is_not_repeated(supervisor, tmp_path, monkeypatch):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(14, 0)))
    crash_at_the_commit(loops, monkeypatch)
    with pytest.raises(Crash):
        loops.tick()
    again = srv.Loops(options(notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=loops.now)
    again.tick()
    assert runs_made(again) == 1 and not kinds(again) and again.store.state()["last_run"]


def test_a_slot_id_ahead_of_the_clock_matches_no_slot(supervisor, tmp_path):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19))

    def entry(day):
        return {"outcome": "ran", "at": local_at(3, 30, day=day).isoformat(), "written": local_at(3, 31, day=day).isoformat()}

    slots = {key_of(loops, "2026-09-19"): entry(19), key_of(loops, "2026-09-25"): entry(25)}
    loops.store.save_state({**loops.store.state(), "slots": slots})
    loops.tick()
    state = loops.store.state()
    assert runs_made(loops) == 1 and not kinds(loops) and "2026-09-25" not in by_day(loops, state)


class FakeStop:
    """The scheduler's stop event on a fake clock: a wait advances time by what it was asked, then runs the events due."""

    def __init__(self, clock: Clock, until: dt.datetime, events):
        self.clock, self.until, self.events = clock, until, sorted(events, key=lambda e: e[0])

    def is_set(self) -> bool:
        return self.clock.at >= self.until

    def wait(self, timeout: float) -> bool:
        assert timeout == srv.TICK_SECONDS
        self.clock.at += dt.timedelta(seconds=timeout)
        while self.events and self.clock.at >= self.events[0][0]:
            self.events.pop(0)[1]()
        return self.is_set()


def local_instant(y: int, mo: int, d: int, h: int, mi: int = 0, sec: int = 0, us: int = 0) -> dt.datetime:
    return dt.datetime(y, mo, d, h, mi, sec, us, tzinfo=ha_zone()).astimezone(dt.UTC)


def drive(loops: srv.Loops, clock: Clock, start: dt.datetime, until: dt.datetime, events=(), seed: bool = True) -> tuple[list[str | None], list[dt.datetime]]:
    """Run the scheduler loop itself between two instants; return the slot ids it ran and the instants it ran them."""
    ran: list[str | None] = []
    at: list[dt.datetime] = []
    clock.at = start
    if seed:  # the night before ran, a day before the start
        before = loops.slot_key(loops.latest_slot(start))
        earlier = start - dt.timedelta(days=1)
        stamp = earlier.isoformat(timespec="seconds")
        loops.log_run(earlier, "nightly", before)
        loops.store.save_state({"last_run": stamp, "slots": {before: {"outcome": "ran", "at": stamp, "written": stamp}}})
    real = loops._run

    def spy(slot_id=None, *rest):
        ran.append(day_of(loops, slot_id))
        at.append(clock.at)
        return real(slot_id, *rest)

    loops._run = spy
    loops.scheduler(FakeStop(clock, until, events))
    return ran, at


def expected_slots(loops: srv.Loops, start: dt.datetime, until: dt.datetime) -> list[str]:
    out, day = [], start.astimezone(ha_zone()).date() - dt.timedelta(days=1)
    while day <= until.astimezone(ha_zone()).date():
        slot = loops.slot_at(day)
        if start < slot <= until - dt.timedelta(minutes=15):
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


def assert_every_slot_ends_once(loops, ran, expected, skipped_ok=None, repeats_ok=False):
    """Each expected slot id holds one outcome in the ledger and a run happened for exactly the ids that ran.
    No id ran twice unless `repeats_ok` (a clock that stepped back makes a night eligible again, once).
    `skipped_ok` pins the ids recorded late; None leaves them free."""
    slots = by_day(loops)
    assert all(i in slots for i in expected), (sorted(slots), expected)
    assert max(collections.Counter(ran).values(), default=0) <= (2 if repeats_ok else 1), ran
    assert {i for i in ran if i in expected} == {i for i in expected if slots[i]["outcome"] == "ran"}, (ran, slots)
    assert set(ran) <= set(expected), (ran, expected)
    if skipped_ok is not None:
        assert sorted(i for i in expected if slots[i]["outcome"] == "late") == sorted(skipped_ok)


SCENARIOS = [
    # name, zone, run_at, start, until, events as (instant, action)
    ("steady UTC", "UTC", "03:30", (2026, 9, 20, 1), (2026, 9, 23, 5), "none"),
    ("steady Chicago", "America/Chicago", "03:30", (2026, 9, 20, 1), (2026, 9, 23, 5), "none"),
    ("spring forward, 03:30", "America/Chicago", "03:30", (2026, 3, 7, 1), (2026, 3, 10, 5), "none"),
    ("spring forward, a slot inside the gap", "America/Chicago", "02:30", (2026, 3, 7, 1), (2026, 3, 10, 5), "none"),
    ("fall back, a slot in the repeated hour", "America/Chicago", "01:30", (2026, 10, 31, 23), (2026, 11, 3, 5), "none"),
    ("fall back, 03:30", "America/Chicago", "03:30", (2026, 10, 31, 23), (2026, 11, 3, 5), "none"),
    # the live run_at: 21:30 on the evenings around each change, 23 and 25 hours after the one before
    ("spring forward, the live 21:30", "America/Chicago", "21:30", (2027, 3, 12, 20), (2027, 3, 16, 5), "none"),
    ("fall back, the live 21:30", "America/Chicago", "21:30", (2026, 10, 30, 20), (2026, 11, 3, 5), "none"),
]


@pytest.mark.parametrize(("name", "tz", "run_at", "start", "until", "events"), SCENARIOS, ids=[s[0] for s in SCENARIOS])
def test_the_scheduler_ends_every_slot_as_one_run(supervisor, tmp_path, zone, name, tz, run_at, start, until, events):
    zone(tz)
    clock = Clock(local_instant(*start))
    loops = scheduled(supervisor, tmp_path, clock, run_at=run_at)
    start_at, until_at = local_instant(*start), local_instant(*until)
    ran, at = drive(loops, clock, start_at, until_at)
    assert_every_slot_ends_once(loops, ran, expected_slots(loops, start_at, until_at), skipped_ok=[])
    for slot_id, when in zip(ran, at, strict=True):
        slot = loops.slot_at(dt.date.fromisoformat(slot_id))
        assert dt.timedelta(0) <= when - slot < dt.timedelta(seconds=srv.TICK_SECONDS), (slot_id, when, slot)
        # on the wall clock too: the zone's own rules, not a fixed offset, place the slot (a gap's 02:30 lands at 03:30)
        wall = when.astimezone(ha_zone()).strftime("%H:%M")
        assert wall == run_at or (slot_id == "2026-03-08" and run_at == "02:30" and wall == "03:30"), (slot_id, wall)


@pytest.mark.parametrize("tz", ["UTC", "America/Chicago"])
@pytest.mark.parametrize("busy_until_min", [31, 45])
def test_a_slot_met_by_a_busy_lock_runs_within_the_grace_or_is_recorded(supervisor, tmp_path, zone, tz, busy_until_min):
    zone(tz)
    clock = Clock(local_instant(2026, 9, 20, 1))
    loops = scheduled(supervisor, tmp_path, clock)
    start, until = local_instant(2026, 9, 20, 1), local_instant(2026, 9, 22, 5)
    events = [(local_instant(2026, 9, 21, 3, 28), loops.lock.acquire), (local_instant(2026, 9, 21, 3, busy_until_min), loops.lock.release)]
    ran, at = drive(loops, clock, start, until, events)
    late = busy_until_min > 40
    assert_every_slot_ends_once(loops, ran, expected_slots(loops, start, until), skipped_ok=["2026-09-21"] if late else [])
    if not late:
        assert at[ran.index("2026-09-21")] >= local_instant(2026, 9, 21, 3, busy_until_min)


@pytest.mark.parametrize("tz", ["UTC", "America/Chicago"])
def test_a_wake_after_a_pause_records_the_night_it_slept_through(supervisor, tmp_path, zone, tz):
    zone(tz)
    clock = Clock(local_instant(2026, 9, 20, 1))
    loops = scheduled(supervisor, tmp_path, clock)
    start, until = local_instant(2026, 9, 20, 1), local_instant(2026, 9, 22, 5)

    def jump():
        clock.at = local_instant(2026, 9, 21, 9)

    ran, _ = drive(loops, clock, start, until, [(local_instant(2026, 9, 21, 2), jump)])
    assert_every_slot_ends_once(loops, ran, expected_slots(loops, start, until), skipped_ok=["2026-09-21"])


@pytest.mark.parametrize("tz", ["UTC", "America/Chicago"])
def test_a_tick_just_before_the_slot_does_not_cost_the_night(supervisor, tmp_path, zone, tz):
    zone(tz)
    clock = Clock(local_instant(2026, 9, 21, 3, 29, 59, 999000))
    loops = scheduled(supervisor, tmp_path, clock)
    start, until = clock.at, local_instant(2026, 9, 22, 5)
    ran, at = drive(loops, clock, start, until)
    assert_every_slot_ends_once(loops, ran, expected_slots(loops, start, until), skipped_ok=[])
    assert at[0] - local_instant(2026, 9, 21, 3, 30) < dt.timedelta(seconds=srv.TICK_SECONDS)


def to(clock: Clock, at: dt.datetime):
    def move():
        clock.at = at

    return move


# A clock that steps, jumps and pauses around the slot of day D. Each returns its events, how many days to
# run, and the ids that must be recorded late (None: any, the class rules alone apply).
def seq_back(loops, clock, slot, day):
    return [(slot + dt.timedelta(minutes=15), to(clock, slot - dt.timedelta(minutes=45)))], 3, []


def seq_ahead_a_day_then_back(loops, clock, slot, day):
    far = slot + dt.timedelta(hours=23)
    return [(slot - dt.timedelta(hours=1), to(clock, far)), (far + dt.timedelta(minutes=30), to(clock, slot - dt.timedelta(minutes=30)))], 4, None


def seq_ahead_hours_then_back(loops, clock, slot, day):
    far = slot + dt.timedelta(hours=5)
    return [(slot - dt.timedelta(hours=1), to(clock, far)), (far + dt.timedelta(minutes=10), to(clock, slot - dt.timedelta(minutes=30)))], 3, None


def pause(nights):
    def seq(loops, clock, slot, day):
        ids = [(day + dt.timedelta(days=n)).isoformat() for n in range(nights + 1)]
        return [(slot - dt.timedelta(hours=1), to(clock, slot + dt.timedelta(days=nights, hours=6)))], nights + 2, ids

    return seq


SEQUENCES = {
    "stepped back an hour after the slot ran": seq_back,
    "ahead a day, then back": seq_ahead_a_day_then_back,
    "ahead hours, then back": seq_ahead_hours_then_back,
    "paused one night": pause(1),
    "paused four nights": pause(4),
}
REPEATS = {"stepped back an hour after the slot ran", "ahead a day, then back", "ahead hours, then back"}
WINDOWS = [("UTC", "03:30", (2026, 9, 21)), ("America/Chicago", "02:30", (2026, 3, 8)), ("America/Chicago", "01:30", (2026, 11, 1))]


@pytest.mark.parametrize("busy", [False, True], ids=["free", "busy"])
@pytest.mark.parametrize("sequence", SEQUENCES, ids=list(SEQUENCES))
@pytest.mark.parametrize(("tz", "run_at", "day"), WINDOWS, ids=["UTC", "Chicago-gap", "Chicago-repeat"])
def test_every_slot_ends_once_whatever_the_clock_does(supervisor, tmp_path, zone, tz, run_at, day, sequence, busy):
    zone(tz)
    clock = Clock(local_instant(*day, 0))
    loops = scheduled(supervisor, tmp_path, clock, run_at=run_at)
    d = dt.date(*day)
    slot = loops.slot_at(d)
    start = local_instant(*day, 0) - dt.timedelta(hours=23)
    events, days, late = SEQUENCES[sequence](loops, clock, slot, d)
    if busy:  # a manual run holds the lock across the slot
        events += [(slot - dt.timedelta(minutes=2), loops.lock.acquire), (slot + dt.timedelta(minutes=1), loops.lock.release)]
    until = start + dt.timedelta(days=days + 1, hours=5)
    ran, _ = drive(loops, clock, start, until, events)
    first, last = loops.latest_slot(start).date() + dt.timedelta(days=1), loops.latest_slot(clock.at).date()
    expected = [(first + dt.timedelta(days=n)).isoformat() for n in range((last - first).days + 1)]
    assert_every_slot_ends_once(loops, ran, expected, skipped_ok=late, repeats_ok=sequence in REPEATS)


@pytest.mark.parametrize("tz", ["UTC", "America/Chicago"])
@pytest.mark.parametrize("minutes_after", [5, 600])
def test_a_state_from_before_the_ledger_neither_repeats_a_run_nor_reports_a_skip(supervisor, tmp_path, zone, tz, minutes_after):
    zone(tz)
    clock = Clock(local_instant(2026, 9, 21, 3, 35))
    loops = scheduled(supervisor, tmp_path, clock)
    slot = loops.slot_at(dt.date(2026, 9, 21))
    loops.store.save_state({"last_run": slot.isoformat(timespec="seconds")})  # as 0.14 left it
    start = slot + dt.timedelta(minutes=minutes_after)
    ran, _ = drive(loops, clock, start, local_instant(2026, 9, 23, 5), seed=False)
    state = loops.store.state()
    assert ran == ["2026-09-22", "2026-09-23"] and not kinds(loops)
    # 0.14 kept no kind of run: its last run may have been a manual one, so its night is unknown and covers nothing
    assert by_day(loops, state)["2026-09-21"]["outcome"] == "unknown"


class TrueClock:
    """True time (`at`, what the scheduler's waits advance) and the reading the scheduler gets, offset from it."""

    def __init__(self, at: dt.datetime):
        self.at = at
        self.offset = dt.timedelta(0)

    def __call__(self) -> dt.datetime:
        return self.at + self.offset


def set_offset(clock: TrueClock, offset: dt.timedelta):
    def move():
        clock.offset = offset

    return move


@pytest.mark.parametrize("tz", ["UTC", "America/Chicago"])
@pytest.mark.parametrize("length", [dt.timedelta(minutes=3), dt.timedelta(days=2)], ids=["brief", "long"])
@pytest.mark.parametrize(
    "offset", [dt.timedelta(hours=1), dt.timedelta(days=1), dt.timedelta(days=3), -dt.timedelta(hours=1), -dt.timedelta(days=1), -dt.timedelta(days=3)], ids=["+1h", "+1d", "+3d", "-1h", "-1d", "-3d"]
)
def test_a_clock_that_was_off_silences_no_true_night(supervisor, tmp_path, zone, tz, offset, length):
    """Against true time: after the clock is right again, each true slot has exactly one run in its window,
    whatever the clock read, ahead or behind, for however long."""
    zone(tz)
    start = local_instant(2026, 9, 21, 0)
    clock = TrueClock(start)
    loops = scheduled(supervisor, tmp_path, clock)
    began = loops.slot_at(dt.date(2026, 9, 22)) + dt.timedelta(minutes=1)  # right after the 22nd's honest run
    ended = began + length
    until = ended + dt.timedelta(days=4)
    ran, at = drive(loops, clock, start, until, [(began, set_offset(clock, offset)), (ended, set_offset(clock, dt.timedelta(0)))])
    assert clock.offset == dt.timedelta(0)
    for n in range(0, 10):
        slot = loops.slot_at(dt.date(2026, 9, 21) + dt.timedelta(days=n))
        if ended <= slot <= until - dt.timedelta(minutes=15):
            inside = [t for t in at if slot <= t <= slot + srv.SLOT_GRACE]
            assert len(inside) == 1, (slot, inside, ran, at)
    # no outcome stays that a clock ahead wrote
    now = clock()
    assert all(dt.datetime.fromisoformat(e["written"]) <= now for e in by_day(loops).values())


def test_a_run_logged_under_a_clock_that_was_ahead_covers_from_now_and_its_outcome_stands_for_no_slot(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=24) + dt.timedelta(minutes=1))
    loops = scheduled(supervisor, tmp_path, clock)
    # the clock read the 25th when the night ran; it reads the 24th again
    ahead = local_at(3, 30, day=25) + dt.timedelta(seconds=5)
    loops.log_run(ahead, "nightly", key_of(loops, "2026-09-25"))
    loops.store.save_state({"last_run": ahead.isoformat(), "slots": {key_of(loops, "2026-09-25"): {"outcome": "ran", "at": ahead.isoformat(), "written": ahead.isoformat()}}})
    loops.tick()
    # that run happened before now, so it covers the 24th; the 25th's outcome is dropped, to be judged when it comes
    state = loops.store.state()
    assert runs_made(loops) == 0 and by_day(loops, state)["2026-09-24"]["outcome"] == "covered" and "2026-09-25" not in by_day(loops, state)
    logged = [json.loads(line) for line in (tmp_path / srv.RUN_LOG).read_text().splitlines()]
    assert logged == [{"started": clock().isoformat(timespec="seconds"), "kind": "nightly", "slot": key_of(loops, "2026-09-25"), "clock_read": ahead.isoformat(timespec="seconds")}]
    # the 25th comes 24 hours after the clamped start: it runs
    clock.at = local_at(3, 30, day=25) + dt.timedelta(minutes=1)
    loops.tick()
    assert runs_made(loops) == 1 and by_day(loops)["2026-09-25"]["outcome"] == "ran"


@pytest.mark.parametrize("nights", [59, 61, 100])
def test_a_long_pause_is_one_line_and_pushes_no_record_out(supervisor, tmp_path, nights):
    clock = Clock(local_at(1, 0, day=1))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=1) - dt.timedelta(days=1))
    failed = {"kind": "failed", "at": "x", "recorded": "x", "detail": "an earlier failure"}
    loops.store.save_state({**loops.store.state(), "missed": [failed]})
    clock.at = local_at(12, 0, day=1) + dt.timedelta(days=nights - 1)
    loops.tick()
    state = loops.store.state()
    lines = state["missed"]
    assert lines[0] == failed and [m["kind"] for m in lines] == ["failed", "late"] and lines[1]["count"] == nights
    assert len(by_day(loops, state)) == min(nights, srv.SLOTS_KEPT) + 1 or len(by_day(loops, state)) == srv.SLOTS_KEPT
    loops.tick()
    assert len(loops.store.state()["missed"]) == 2


def test_a_crash_between_the_latest_and_the_history_write_is_repaired_once(supervisor, tmp_path, monkeypatch):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19))
    monkeypatch.setattr(loops.store, "add_history", lambda run: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        loops.tick()
    assert runs_made(loops) == 0 and loops.store.latest()
    again = srv.Loops(options(notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=loops.now)
    again.tick()
    assert runs_made(again) == 1 and not kinds(again) and by_day(again)["2026-09-20"]["outcome"] == "ran"
    again.store.add_history(again.store.latest())  # a repeated repair adds no second row
    assert runs_made(again) == 1


def test_a_summary_lost_after_a_crash_is_recorded(supervisor, tmp_path, monkeypatch):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19), notify_target="mobile_app_test")
    crash_at_the_commit(loops, monkeypatch)
    with pytest.raises(Crash):
        loops.tick()
    again = srv.Loops(options(notify_target="mobile_app_test"), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=loops.now)
    again.tick()
    assert kinds(again) == ["summary_lost"] and "saved" in again.store.state()["missed"][0]["detail"]


@pytest.mark.parametrize(("failure", "reason"), [("raise", "OSError"), ("http", "HTTP 502")])
def test_a_summary_that_was_not_sent_is_recorded(supervisor, tmp_path, monkeypatch, failure, reason):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19), notify_target="mobile_app_test")
    monkeypatch.setattr(loops.api, "post_core", (lambda *a: (_ for _ in ()).throw(OSError("secret-token-xyz"))) if failure == "raise" else (lambda *a: 502))
    loops.tick()
    state = loops.store.state()
    assert runs_made(loops) == 1 and by_day(loops, state)["2026-09-20"]["outcome"] == "ran"
    assert kinds(loops) == ["summary_lost"] and reason in state["missed"][0]["detail"] and "secret-token-xyz" not in state["missed"][0]["detail"]


def test_a_summary_with_no_target_is_not_a_loss(supervisor, tmp_path):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(3, 30)), last_run=local_at(3, 30, day=19))
    loops.tick()
    assert runs_made(loops) == 1 and not kinds(loops)


HEARTBEAT_TOKEN = "hb-token-0123456789abcdef"


class FakeReceiver(BaseHTTPRequestHandler):
    """The heartbeat receiver: records each ping and answers `status`."""

    pings: ClassVar[list] = []
    status: ClassVar[int] = 200
    location: ClassVar[str | None] = None

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        FakeReceiver.pings.append((self.path, self.headers.get("Authorization"), self.rfile.read(length).decode()))
        self.send_response(FakeReceiver.status if self.command == "POST" else 200)
        if FakeReceiver.location and self.command == "POST":
            self.send_header("Location", FakeReceiver.location)
        self.send_header("Content-Length", "3")
        self.end_headers()
        self.wfile.write(b"ok\n")

    do_GET = do_POST


@pytest.fixture
def receiver():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeReceiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeReceiver.pings.clear()
    FakeReceiver.status = 200
    FakeReceiver.location = None
    yield f"http://127.0.0.1:{server.server_address[1]}/ping/loops-nightly"
    server.shutdown()


def with_heartbeat(supervisor, tmp_path, clock, url, **extra) -> srv.Loops:
    return scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19), **{"heartbeat_url": url, "heartbeat_token": HEARTBEAT_TOKEN, **extra})


def test_a_nightly_that_finishes_pings_the_receiver_once(supervisor, tmp_path, receiver):
    loops = with_heartbeat(supervisor, tmp_path, Clock(local_at(3, 30)), receiver)
    loops.tick()
    loops.tick()  # the slot is settled: no second run, no second ping
    assert runs_made(loops) == 1 and not kinds(loops)
    assert FakeReceiver.pings == [("/ping/loops-nightly", f"Bearer {HEARTBEAT_TOKEN}", "")]


@pytest.mark.parametrize("query", ["", "?source=nightly"])
def test_a_nightly_that_raises_pings_fail_with_the_exception_type(supervisor, tmp_path, receiver, monkeypatch, query):
    loops = with_heartbeat(supervisor, tmp_path, Clock(local_at(3, 30)), f"{receiver}/{query}")
    monkeypatch.setattr(loops, "loop4", lambda now: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        loops.tick()
    assert FakeReceiver.pings == [(f"/ping/loops-nightly/fail{query}", f"Bearer {HEARTBEAT_TOKEN}", "the nightly run raised ZeroDivisionError")]
    assert kinds(loops) == ["failed"] and by_day(loops)["2026-09-20"]["outcome"] == "failed"


def test_the_run_at_start_of_a_new_install_pings_too(supervisor, tmp_path, receiver):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(14, 0)), heartbeat_url=receiver, heartbeat_token=HEARTBEAT_TOKEN)
    loops.tick()
    assert runs_made(loops) == 1 and [p[0] for p in FakeReceiver.pings] == ["/ping/loops-nightly"]


def test_a_manual_run_and_a_skipped_night_send_nothing(supervisor, tmp_path, receiver):
    clock = Clock(local_at(14, 0))
    loops = with_heartbeat(supervisor, tmp_path, clock, receiver)
    loops.tick()  # 03:30 was skipped: the receiver's deadline reports it, not a ping
    assert loops.run_once() is not None
    assert runs_made(loops) == 1 and kinds(loops) == ["late"] and FakeReceiver.pings == []


@pytest.mark.parametrize("missing", ["heartbeat_url", "heartbeat_token"])
def test_without_both_options_no_heartbeat_is_sent(supervisor, tmp_path, receiver, missing):
    loops = with_heartbeat(supervisor, tmp_path, Clock(local_at(3, 30)), receiver, **{missing: ""})
    loops.tick()
    assert runs_made(loops) == 1 and not kinds(loops) and FakeReceiver.pings == []


@pytest.mark.parametrize(("answer", "reason"), [(401, "HTTP 401"), (None, "URLError")])
def test_a_heartbeat_not_delivered_is_a_line_on_the_page_and_the_run_stands(supervisor, tmp_path, receiver, answer, reason):
    url = receiver if answer else "http://127.0.0.1:9/ping/loops-nightly"  # port 9: nothing listens
    FakeReceiver.status = answer or 200
    loops = with_heartbeat(supervisor, tmp_path, Clock(local_at(3, 30)), url)
    loops.tick()
    state = loops.store.state()
    assert runs_made(loops) == 1 and by_day(loops, state)["2026-09-20"]["outcome"] == "ran"
    assert kinds(loops) == ["heartbeat_lost"] and reason in state["missed"][0]["detail"]
    assert HEARTBEAT_TOKEN not in json.dumps(state)


@pytest.mark.parametrize("url", ["data:,heartbeat", "https:///ping", "http://[bad/ping"])
def test_a_heartbeat_requires_an_http_or_https_url_with_a_host(url):
    assert srv.hb.ping({"heartbeat_url": url, "heartbeat_token": HEARTBEAT_TOKEN}) == "invalid heartbeat URL"


def test_a_heartbeat_does_not_follow_a_redirect(receiver):
    FakeReceiver.status = 302
    FakeReceiver.location = "/elsewhere"
    assert srv.hb.ping({"heartbeat_url": receiver, "heartbeat_token": HEARTBEAT_TOKEN}) == "HTTP 302"
    assert FakeReceiver.pings == [("/ping/loops-nightly", f"Bearer {HEARTBEAT_TOKEN}", "")]


def test_a_start_while_a_run_is_running_is_dropped_never_queued(supervisor, tmp_path, caplog):
    clock = Clock(local_at(3, 30))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    done = threading.Event()
    with loops.exclusive() as held:
        assert held
        mark = {"started": local_at(3, 29).isoformat(timespec="seconds"), "slot": None}
        loops.store.save_state({**loops.store.state(), "running": mark})
        assert loops.schedule()["running"] is True
        results = []
        worker = threading.Thread(target=lambda: (results.append(loops.run_once()), loops.tick(), done.set()))
        with caplog.at_level("INFO", logger="loops"):
            worker.start()
            assert done.wait(10), "a second start waited for the lock instead of being dropped"
        assert results == [None] and runs_made(loops) == 0
        assert sum("start dropped" in r.getMessage() for r in caplog.records) == 2
        # the live run's own mark is not taken for a dead run's
        assert loops.store.state()["running"] == mark
    worker.join()


def test_post_run_while_running_answers_409(supervisor, tmp_path):
    loops = scheduled(supervisor, tmp_path, Clock(NOW))
    http = srv.serve(loops, 0, host="127.0.0.1", fixed_peers=("127.0.0.1",))
    base = f"http://127.0.0.1:{http.server_address[1]}"
    try:
        with loops.exclusive():
            req = urllib.request.Request(base + "/api/run", data=b"{}", method="POST")
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(req, timeout=10)
            assert err.value.code == 409
            assert json.loads(urllib.request.urlopen(base + "/api/schedule.json").read())["running"] is True
        assert json.loads(urllib.request.urlopen(base + "/api/schedule.json").read())["running"] is False
    finally:
        http.shutdown()


# ------------------------------------------------------------------ the slot is placed in Home Assistant's zone

LOOPS_DIR = Path(__file__).resolve().parent.parent / "loops"
CHICAGO = ZoneInfo("America/Chicago")
DATE_CLASSES = ("datetime", "date")


def process_zone_reads(source: str) -> list[str]:
    """The calls in `source` that read the process's zone or make a naive time: `.astimezone()` with no zone, and
    `now()`, `today()`, `utcnow()` or `fromtimestamp(t)` with none on the datetime module's `datetime` or `date`
    class, however the module or class is imported or renamed."""
    tree = ast.parse(source)
    modules, classes = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {a.asname or a.name for a in node.names if a.name == "datetime"}
        elif isinstance(node, ast.ImportFrom) and node.module == "datetime":
            classes |= {a.asname or a.name for a in node.names if a.name in DATE_CLASSES}

    def date_class(node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in classes
        return isinstance(node, ast.Attribute) and node.attr in DATE_CLASSES and isinstance(node.value, ast.Name) and node.value.id in modules

    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name, zoned = node.func.attr, bool(node.args) or bool(node.keywords)
        on_class = date_class(node.func.value)
        if (
            (name == "astimezone" and not zoned)
            or (name in ("now", "today") and on_class and not zoned)
            or (name == "utcnow" and on_class)
            or (name == "fromtimestamp" and on_class and len(node.args) < 2 and not any(k.arg == "tz" for k in node.keywords))
        ):
            found.append(f"line {node.lineno}: {ast.unparse(node)}")
    return found


def test_the_source_check_sees_a_call_and_not_a_comment_or_a_string():
    sample = (
        "import datetime as dt\n"
        "# now.astimezone() and dt.datetime.now() in a comment\n"
        "text = 'x.astimezone()'\n"
        "a = now.astimezone()\n"
        "b = dt.datetime.now()\n"
        "c = dt.date.today()\n"
        "d = dt.datetime.fromtimestamp(0)\n"
        "ok = (now.astimezone(tz), dt.datetime.now(dt.UTC), self.now(), dt.datetime.fromtimestamp(0, dt.UTC))\n"
        "from datetime import datetime as Stamp, date\n"
        "import datetime as when\n"
        "e = Stamp.now()\n"
        "f = date.today()\n"
        "g = when.datetime.utcnow()\n"
        "fine = (clock.now(), datetime.now(), Stamp.now(tz))\n"
    )
    assert [f.split(":")[0] for f in process_zone_reads(sample)] == ["line 4", "line 5", "line 6", "line 7", "line 11", "line 12", "line 13"]


def test_no_add_on_code_reads_the_process_zone():
    """The add-on's process has no TZ, so its zone is not Home Assistant's: local time is read through Loops.tz()."""
    found = {p.name: process_zone_reads(p.read_text(encoding="utf-8")) for p in sorted(LOOPS_DIR.glob("*.py"))}
    assert len(found) >= 8 and not {n: f for n, f in found.items() if f}


SLOT_PROBE = """
import datetime as dt, json, sys
sys.path.insert(0, sys.argv[1])
import server as srv


class Core:
    def core(self, path):
        return {"time_zone": "America/Chicago"}


out = {}
for run_at in ("21:30", "03:30", "02:30", "01:30", "00:00", "23:59"):
    loops = srv.Loops({"run_at": run_at}, sys.argv[2], api=Core())
    for start in (dt.datetime(2026, 3, 6, tzinfo=dt.UTC), dt.datetime(2026, 10, 30, tzinfo=dt.UTC), dt.datetime(2026, 11, 10, tzinfo=dt.UTC)):
        for h in range(0, 24 * 4, 1):
            now = start + dt.timedelta(hours=h, minutes=17)
            out[f"{run_at} {now.isoformat()}"] = [loops.latest_slot(now).isoformat(), loops.next_slot(now).isoformat()]
print(json.dumps(out, sort_keys=True))
"""


def test_the_slot_does_not_depend_on_the_process_zone(tmp_path):
    """By effect: the same slots under any process zone, each process reading Home Assistant's zone from its Core."""
    seen = {}
    for name in ("UTC", "America/Chicago", "Asia/Kolkata", "Pacific/Kiritimati"):
        env = {**os.environ, "TZ": name}
        proc = subprocess.run([sys.executable, "-I", "-c", SLOT_PROBE, str(LOOPS_DIR), str(tmp_path)], env=env, capture_output=True, text=True, timeout=120, check=False)
        assert proc.returncode == 0, proc.stderr
        seen[name] = json.loads(proc.stdout)
    assert len(seen["UTC"]) == 6 * 3 * 96
    assert all(v == seen["UTC"] for v in seen.values()), [k for k in seen["UTC"] if any(v.get(k) != seen["UTC"][k] for v in seen.values())][:5]
    assert seen["UTC"]["21:30 2026-11-10T16:17:00+00:00"] == ["2026-11-09T21:30:00-06:00", "2026-11-10T21:30:00-06:00"]


@pytest.mark.parametrize(
    ("run_at", "day", "instant", "wall"),
    [
        # 02:30 does not exist on 2026-03-08: read at CST, the offset before the change, it is 08:30 UTC, 03:30 CDT
        ("02:30", dt.date(2026, 3, 8), dt.datetime(2026, 3, 8, 8, 30, tzinfo=dt.UTC), "03:30 -0500"),
        # 01:30 happens twice on 2026-11-01: the first, at CDT, the offset before the change, is 06:30 UTC
        ("01:30", dt.date(2026, 11, 1), dt.datetime(2026, 11, 1, 6, 30, tzinfo=dt.UTC), "01:30 -0500"),
    ],
    ids=["skipped", "repeated"],
)
def test_a_wall_time_a_clock_change_skips_or_repeats_is_placed_by_the_offset_before_the_change(supervisor, tmp_path, zone, run_at, day, instant, wall):
    zone("America/Chicago")
    start = dt.datetime.combine(day, dt.time(0), CHICAGO).astimezone(dt.UTC)
    clock = Clock(start)
    loops = scheduled(supervisor, tmp_path, clock, run_at=run_at)
    slot = loops.slot_at(day)
    # compared in UTC: Python never calls an instant in a repeated hour equal to one in another zone
    assert slot.astimezone(dt.UTC) == instant and slot.strftime("%H:%M %z") == wall and slot.date() == day
    assert loops.next_slot(instant - dt.timedelta(seconds=1)).astimezone(dt.UTC) == instant and loops.latest_slot(instant).astimezone(dt.UTC) == instant
    # an hour later the wall clock may read the time again; the next slot is the next day's
    assert loops.next_slot(instant + dt.timedelta(hours=1)) == loops.slot_at(day + dt.timedelta(days=1))
    # the scheduler runs that night once, at that instant, and records nothing late
    ran, at = drive(loops, clock, start, start + dt.timedelta(hours=8))
    assert ran == [day.isoformat()] and dt.timedelta(0) <= at[0] - instant < dt.timedelta(seconds=srv.TICK_SECONDS) and not kinds(loops)


@pytest.mark.parametrize("back_after", [9, 11], ids=["inside the grace", "after the grace"])
def test_a_tick_while_core_does_not_answer_runs_settles_and_skips_nothing(supervisor, tmp_path, zone, monkeypatch, caplog, back_after):
    zone("America/Chicago")
    slot = dt.datetime(2026, 11, 11, 21, 30, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(slot - dt.timedelta(minutes=1))
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    loops.store.save_state({"last_run": "2026-11-11T03:30:00+00:00"})
    before = (tmp_path / "state.json").read_bytes()
    monkeypatch.setitem(SUPERVISOR, "/core/api/config", None)
    with caplog.at_level("WARNING", logger="loops"):
        for minute in range(back_after):
            clock.at = slot + dt.timedelta(minutes=minute)
            loops.tick()
            assert loops.schedule()["next"] is None
    assert (tmp_path / "state.json").read_bytes() == before and runs_made(loops) == 0
    assert sum("time zone" in r.getMessage() for r in caplog.records) == 1
    monkeypatch.setitem(SUPERVISOR, "/core/api/config", {"time_zone": "America/Chicago"})
    clock.at = slot + dt.timedelta(minutes=back_after)
    loops.tick()
    state = loops.store.state()
    assert by_day(loops, state)["2026-11-10"]["outcome"] == "unknown"  # 0.14's last run, which may have been manual
    if back_after <= 10:
        assert runs_made(loops) == 1 and by_day(loops, state)["2026-11-11"]["outcome"] == "ran" and not kinds(loops)
    else:
        assert runs_made(loops) == 0 and by_day(loops, state)["2026-11-11"]["outcome"] == "late" and kinds(loops) == ["late"]
        assert "the 2026-11-11 21:30 run was skipped" in state["missed"][0]["detail"]
    assert loops.schedule()["next"] == "2026-11-12T21:30:00-06:00"


def test_a_tick_while_the_clock_is_not_synced_runs_settles_and_skips_nothing(supervisor, tmp_path, zone, monkeypatch, caplog):
    """The Supervisor's dt_synchronized false holds the nightly slot the way an unknown zone does; once synced, the
    night runs if it is still within its grace."""
    zone("America/Chicago")
    slot = dt.datetime(2026, 11, 11, 21, 30, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(slot - dt.timedelta(minutes=1))
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    loops.store.save_state({"last_run": "2026-11-11T03:30:00+00:00"})
    before = (tmp_path / "state.json").read_bytes()
    monkeypatch.setitem(SUPERVISOR, "/host/info", {"disk_used": 44.0, "disk_total": 50.0, "dt_synchronized": False})
    with caplog.at_level("WARNING", logger="loops"):
        for minute in range(5):
            clock.at = slot + dt.timedelta(minutes=minute)
            loops.tick()
            assert "not synced" in (loops.schedule()["clock"] or "")
    assert (tmp_path / "state.json").read_bytes() == before and runs_made(loops) == 0
    assert sum("not synced" in r.getMessage() for r in caplog.records) == 1
    monkeypatch.setitem(SUPERVISOR, "/host/info", {"disk_used": 44.0, "disk_total": 50.0, "dt_synchronized": True})
    clock.at = slot + dt.timedelta(minutes=5)
    loops.tick()
    assert runs_made(loops) == 1 and by_day(loops, loops.store.state())["2026-11-11"]["outcome"] == "ran"
    assert loops.schedule()["clock"] is None


def test_the_clock_state_is_read_live_and_a_held_night_says_the_clock_held_it(supervisor, tmp_path, zone, monkeypatch, caplog):
    zone("America/Chicago")
    slot = dt.datetime(2026, 11, 11, 21, 30, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(slot - dt.timedelta(minutes=1))
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    loops.store.save_state({"last_run": "2026-11-11T03:30:00+00:00"})
    unsynced = {"disk_used": 44.0, "disk_total": 50.0, "dt_synchronized": False}
    monkeypatch.setitem(SUPERVISOR, "/host/info", unsynced)
    # read live: no tick has run yet
    assert "not synced" in loops.schedule()["clock"]
    for minute in range(0, 30, 5):
        clock.at = slot + dt.timedelta(minutes=minute)
        loops.tick()
    monkeypatch.setitem(SUPERVISOR, "/host/info", {**unsynced, "dt_synchronized": True})
    assert loops.schedule()["clock"] is None
    clock.at = slot + dt.timedelta(minutes=30)
    loops.tick()
    state = loops.store.state()
    assert by_day(loops, state)["2026-11-11"]["outcome"] == "late"
    assert "host clock was reported not synced" in state["missed"][-1]["detail"]
    # an unreadable reply is said as unreadable, not as synced
    monkeypatch.setitem(SUPERVISOR, "/host/info", {**unsynced})
    loops.schedule()
    monkeypatch.setitem(SUPERVISOR, "/host/info", None)
    with caplog.at_level("INFO", logger="loops"):
        loops.schedule()
    assert any("could not be read" in r.getMessage() for r in caplog.records)
    assert not any("synced again" in r.getMessage() for r in caplog.records)


def test_a_tick_places_slots_on_a_reading_taken_after_its_clock_check(supervisor, tmp_path, monkeypatch):
    """The clock can sync and step forward while the check waits on the Supervisor: the run log is judged on a reading
    taken after it, so a start the stale reading would call ahead is not clamped and rewritten."""
    slot = local_at(3, 30, day=25)
    clock = Clock(slot + dt.timedelta(seconds=30))
    loops = scheduled(supervisor, tmp_path, clock)
    loops.log_run(slot + dt.timedelta(minutes=1), "nightly", key_of(loops, "2026-09-25"))
    loops.store.save_state({"last_run": (slot - dt.timedelta(days=1)).isoformat()})
    before = (tmp_path / srv.RUN_LOG).read_bytes()

    def synced_and_stepped():
        clock.at = slot + dt.timedelta(minutes=10)

    monkeypatch.setattr(loops, "clock_unsynced", synced_and_stepped)
    loops.tick()
    assert (tmp_path / srv.RUN_LOG).read_bytes() == before
    assert runs_made(loops) == 0 and by_day(loops)["2026-09-25"]["outcome"] == "ran"


@pytest.mark.parametrize(
    ("last_run", "now", "hours"),
    [
        ("2026-11-01T02:30:00+00:00", "2026-11-02T03:30:00+00:00", 25),  # 21:30 CDT to 21:30 CST across the fall-back
        ("2026-11-02T03:30:00+00:00", "2026-11-03T03:30:00+00:00", 24),
        (None, "2026-11-03T03:30:00+00:00", 24),
        ("2026-10-20T03:30:00+00:00", "2026-11-03T03:30:00+00:00", 24),  # no recent run: one day
        ("2026-11-04T03:30:00+00:00", "2026-11-03T03:30:00+00:00", 24),  # a last run ahead of the clock: one day
    ],
)
def test_the_logbook_window_starts_at_the_previous_run(last_run, now, hours):
    """Override mining reads from the previous run, so a 25-hour night at the fall-back change loses no hour; with no
    recent run it reads one day."""
    at = dt.datetime.fromisoformat(now)
    since = srv.logbook_since({"last_run": last_run} if last_run else {}, at)
    assert at - since == dt.timedelta(hours=hours)


UPGRADES = [
    # deploy time (Chicago wall time), last_run as 0.14 left it, slot ids the first tick runs, slot ids it records late
    ("10:00, the morning after the live run", (2026, 11, 11, 10, 0), "2026-11-11T03:30:00+00:00", [], []),
    ("21:35, 0.14 stopped before tonight's run", (2026, 11, 11, 21, 35), "2026-11-11T03:30:00+00:00", ["2026-11-11"], []),
    ("21:35, 0.14 ran tonight at 21:30", (2026, 11, 11, 21, 35), "2026-11-12T03:30:00+00:00", [], []),
    ("22:00, 0.14 ran tonight at 21:30", (2026, 11, 11, 22, 0), "2026-11-12T03:30:00+00:00", [], []),
    ("22:00, 0.14 did not run tonight", (2026, 11, 11, 22, 0), "2026-11-11T03:30:00+00:00", [], ["2026-11-11"]),
]


@pytest.mark.parametrize(("name", "deploy", "last_run", "first_runs", "first_late"), UPGRADES, ids=[u[0] for u in UPGRADES])
def test_the_upgrade_from_the_live_state(supervisor, tmp_path, zone, name, deploy, last_run, first_runs, first_late):
    """The live 0.14 state: no ledger, the last run at 03:30 UTC, Home Assistant in America/Chicago, and the deploy
    setting `run_at` to 21:30 so the run stays at 21:30 Chicago time. Nothing runs in the day, no night runs twice."""
    zone("America/Chicago")
    at = dt.datetime(*deploy, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(at)
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    loops.store.save_state({"last_run": last_run})
    # the first tick
    ran, _ = drive(loops, clock, at, at + dt.timedelta(seconds=1), seed=False)
    state = loops.store.state()
    seeded = dt.datetime.fromisoformat(last_run).astimezone(CHICAGO).date().isoformat()
    assert ran == first_runs and kinds(loops) == ["late"] * len(first_late)
    assert by_day(loops, state)[seeded] == {"outcome": "unknown", "at": last_run, "written": last_run}
    assert sorted(i for i, e in by_day(loops, state).items() if e["outcome"] == "late") == first_late
    # the nights after: each runs once, at 21:30 Chicago time
    ran, when = drive(loops, clock, clock.at, dt.datetime(2026, 11, 13, 23, 0, tzinfo=CHICAGO).astimezone(dt.UTC), seed=False)
    assert ran == [d for d in ("2026-11-11", "2026-11-12", "2026-11-13") if d not in (*first_runs, *first_late, seeded)]
    for slot_id, t in zip(ran, when, strict=True):
        local = t.astimezone(CHICAGO)
        assert local.date().isoformat() == slot_id and local.strftime("%H:%M") == "21:30", (slot_id, local)
    assert kinds(loops) == ["late"] * len(first_late)


# ------------------------------------------------------------------ paths the nightly depends on: store files, the zone


def bad_states() -> dict[str, bytes]:
    """state.json as a crash, a full disk or a bug could leave it, each with a last run the night before."""
    last = local_at(3, 30, day=18).isoformat(timespec="seconds")
    shaped = {
        "a list": [],
        "a ledger entry without its time": {"last_run": last, "slots": {"2026-09-18": {"outcome": "ran"}}},
        "a ledger key that is not a date": {"last_run": last, "slots": {"yesterday": {"outcome": "ran", "at": last}}},
        "a ledger time without an offset": {"last_run": last, "slots": {"2026-09-18": {"outcome": "ran", "at": "2026-09-18T03:30:00"}}},
        "a last run that is not a time": {"last_run": 5},
        "a running mark that is not an object": {"last_run": last, "running": "x"},
        "missed that is not a list": {"last_run": last, "missed": {"kind": "late"}},
        "a ledger that is a list": {"last_run": last, "slots": []},
        "a ledger that is an empty string": {"last_run": last, "slots": ""},
        "a ledger that is zero": {"last_run": last, "slots": 0},
        "a ledger that is false": {"last_run": last, "slots": False},
        "a ledger entry that is a string": {"last_run": last, "slots": {"2026-09-18": "ran"}},
        "a last run that is an empty string": {"last_run": ""},
        "a running mark whose start has no offset": {"last_run": last, "running": {"started": "2026-09-18T03:30:00", "slot": None}},
        "a running mark whose slot is a number": {"last_run": last, "running": {"started": last, "slot": 5}},
    }
    return {"empty": b"", "truncated": b'{"last_run": "2026-09-', **{k: json.dumps(v).encode() for k, v in shaped.items()}}


@pytest.mark.parametrize("content", list(bad_states().values()), ids=list(bad_states()))
def test_a_state_that_cannot_be_read_is_set_aside_and_no_night_is_lost(supervisor, tmp_path, content):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    assert runs_made(loops) == 1
    (tmp_path / "state.json").write_bytes(content)
    for hour in (9, 14, 20):  # the rest of the day: nothing runs, nothing raises
        clock.at = local_at(hour, 0, day=19)
        loops.tick()
    assert runs_made(loops) == 1
    sched = loops.schedule()
    assert [m["kind"] for m in sched["missed"]] == ["unreadable"] and "state.json" in sched["missed"][0]["detail"]
    aside = [p for p in tmp_path.iterdir() if p.name.startswith("state.json.unreadable-")]
    assert len(aside) == 1 and aside[0].read_bytes() == content
    clock.at = local_at(3, 30, day=20)
    loops.tick()
    state = loops.store.state()
    assert runs_made(loops) == 2 and by_day(loops, state)["2026-09-20"]["outcome"] == "ran" and kinds(loops) == ["unreadable"]


def test_a_state_lost_while_the_run_record_stays_runs_nothing_in_the_day(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    (tmp_path / "state.json").unlink()
    clock.at = local_at(14, 0, day=19)
    loops.tick()  # a lost state is not a new install: no first run at midday
    assert runs_made(loops) == 1 and kinds(loops) == ["unreadable"] and "missing" in loops.store.state()["missed"][0]["detail"]
    clock.at = local_at(3, 30, day=20)
    loops.tick()
    assert runs_made(loops) == 2 and by_day(loops)["2026-09-20"]["outcome"] == "ran"


def test_a_run_history_that_cannot_be_read_is_set_aside_and_the_night_runs(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    (tmp_path / "history.json").write_bytes(b'[{"ran_at": "2026-09-')
    clock.at = local_at(3, 30, day=20)
    loops.tick()
    state = loops.store.state()
    assert by_day(loops, state)["2026-09-20"]["outcome"] == "ran" and "running" not in state
    assert [h["ran_at"] for h in loops.store.history()] == [clock().isoformat(timespec="seconds")]
    assert kinds(loops) == ["unreadable"] and "history.json" in state["missed"][0]["detail"]
    assert len([p for p in tmp_path.iterdir() if p.name.startswith("history.json.unreadable-")]) == 1


def test_a_run_record_that_cannot_be_read_after_a_crash_is_recorded_and_the_next_night_runs(supervisor, tmp_path):
    started = local_at(3, 30, day=19)
    clock = Clock(started + dt.timedelta(minutes=4))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.store.save_state({**loops.store.state(), "running": {"started": started.isoformat(timespec="seconds"), "slot": key_of(loops, "2026-09-19")}})
    (tmp_path / "latest.json").write_bytes(b"")
    loops.tick()
    assert runs_made(loops) == 0 and "running" not in loops.store.state()
    assert sorted(kinds(loops)) == ["interrupted", "unreadable"]
    clock.at = local_at(3, 30, day=20)
    loops.tick()
    assert runs_made(loops) == 1 and by_day(loops)["2026-09-20"]["outcome"] == "ran"


def test_a_run_record_the_page_could_not_read_is_on_the_page_after_the_night_runs(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    (tmp_path / "latest.json").write_bytes(b"{")
    clock.at = local_at(14, 0, day=19)
    assert loops.store.latest() is None  # the page asks for the latest run during the day
    clock.at = local_at(3, 30, day=20)
    loops.tick()  # the line written with the run's mark stays through the run's own commit
    state = loops.store.state()
    assert by_day(loops, state)["2026-09-20"]["outcome"] == "ran" and kinds(loops) == ["unreadable"] and "latest.json" in state["missed"][0]["detail"]


def test_a_zone_change_while_running_moves_the_slot_and_the_days(supervisor, tmp_path, zone):
    zone("America/Chicago")
    new_york = ZoneInfo("America/New_York")
    start = dt.datetime(2026, 11, 16, 12, 0, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(start)
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    assert loops.collector.tz == CHICAGO
    until = dt.datetime(2026, 11, 18, 23, 0, tzinfo=new_york).astimezone(dt.UTC)
    ran, at = drive(loops, clock, start, until, [(start + dt.timedelta(hours=1), lambda: zone("America/New_York"))])
    assert [t.astimezone(new_york).strftime("%Y-%m-%d %H:%M") for t in at] == ["2026-11-16 21:30", "2026-11-17 21:30", "2026-11-18 21:30"], at
    assert ran == ["2026-11-16", "2026-11-17", "2026-11-18"] and not kinds(loops)
    assert loops.collector.tz == new_york and loops.schedule()["next"] == "2026-11-19T21:30:00-05:00"


def test_a_zone_change_that_moves_the_slot_into_the_past_records_that_night_and_repeats_none(supervisor, tmp_path, zone):
    zone("America/Chicago")
    tokyo = ZoneInfo("Asia/Tokyo")
    start = dt.datetime(2026, 11, 16, 12, 0, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(start)
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    until = dt.datetime(2026, 11, 18, 23, 0, tzinfo=tokyo).astimezone(dt.UTC)
    # at 13:00 Chicago it is already the 17th in Tokyo: the 16th's 21:30 there has passed
    ran, at = drive(loops, clock, start, until, [(start + dt.timedelta(hours=1), lambda: zone("Asia/Tokyo"))])
    assert ran == ["2026-11-17", "2026-11-18"] and [t.astimezone(tokyo).strftime("%H:%M") for t in at] == ["21:30", "21:30"]
    # Tokyo's 16th, past when the zone changed, came 18.5 hours after the last run: covered by it, not skipped
    assert kinds(loops) == ["covered"] and by_day(loops)["2026-11-16"]["outcome"] == "covered"


def test_core_not_answering_at_the_slot_does_not_cost_a_night_once_the_zone_is_known(supervisor, tmp_path, zone, monkeypatch):
    zone("America/Chicago")
    start = dt.datetime(2026, 11, 16, 12, 0, tzinfo=CHICAGO).astimezone(dt.UTC)
    clock = Clock(start)
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    down = [(dt.datetime(2026, 11, 16, 20, 0, tzinfo=CHICAGO).astimezone(dt.UTC), lambda: monkeypatch.setitem(SUPERVISOR, "/core/api/config", None))]
    ran, at = drive(loops, clock, start, dt.datetime(2026, 11, 16, 23, 0, tzinfo=CHICAGO).astimezone(dt.UTC), down)
    assert ran == ["2026-11-16"] and at[0].astimezone(CHICAGO).strftime("%H:%M") == "21:30" and not kinds(loops)


class ZoneOnly:
    def core(self, path):
        assert path == "/config"
        return {"time_zone": "America/Chicago"}


def stop_after(waits: int) -> threading.Event:
    stop, seen = threading.Event(), []

    def wait(seconds):
        seen.append(seconds)
        if len(seen) >= waits:
            stop.set()
        return stop.is_set()

    stop.wait = wait
    return stop


def test_a_heartbeat_file_that_cannot_be_read_does_not_stop_the_collector(tmp_path):
    loops = srv.Loops(options(), str(tmp_path), api=ZoneOnly())
    (tmp_path / "alive.json").write_bytes(b"")
    asked = []

    class Down:
        def __enter__(self):
            asked.append(1)
            raise OSError("Core restarting")

        def __exit__(self, *a):
            return False

    loops.socket = Down
    loops.run_collector(stop_after(3))
    assert asked, "the collector never asked Core for the event stream"


class SteppedStop:
    """The collector's stop event on a fake clock: each wait moves the clock on by what it was asked."""

    def __init__(self, clock: Clock, until: dt.datetime):
        self.clock, self.until, self.stopped = clock, until, False

    def is_set(self) -> bool:
        return self.stopped or self.clock.at >= self.until

    def set(self) -> None:
        self.stopped = True

    def wait(self, seconds: float) -> bool:
        self.clock.at += dt.timedelta(seconds=seconds)
        return self.is_set()


def test_a_collector_whose_every_connect_fails_warns_with_the_current_cause_and_clears_on_reconnect(tmp_path):
    clock = Clock(NOW)
    loops = srv.Loops(options(), str(tmp_path), api=ZoneOnly(), now=clock)
    stop = SteppedStop(clock, NOW + dt.timedelta(hours=2))
    seen = []

    class Refused:
        def __enter__(self):
            # Core restarting at first, then refusing: the warning names what fails now
            raise (OSError("Core restarting") if clock.at < NOW + dt.timedelta(minutes=10) else ConnectionRefusedError("refused"))

        def __exit__(self, *a):
            return False

    class Up:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def subscribe(self, kind):
            return 1

        def events(self, sub):
            seen.append(loops.loop4(clock()))
            stop.set()
            return iter(())

    def socket():
        if clock.at < NOW + dt.timedelta(minutes=30):
            return Refused()
        seen.append(loops.loop4(clock()))
        return Up()

    loops.socket = socket
    loops.run_collector(stop)
    failing, connected = seen[-2], seen[-1]
    assert [f["severity"] for f in failing] == ["warn", "info"], failing
    assert failing[0]["title"].startswith("manual-action collector not recording since") and failing[0]["title"].endswith("ConnectionRefusedError: refused")
    assert [f["severity"] for f in connected] == ["info"], connected


def test_a_collector_down_a_moment_is_no_warning(tmp_path):
    clock = Clock(NOW)
    loops = srv.Loops(options(), str(tmp_path), api=ZoneOnly(), now=clock)
    loops.collector.failed("OSError: Core restarting", clock())
    clock.at += dt.timedelta(minutes=2)
    assert [f["severity"] for f in loops.loop4(clock())] == ["info"]
    clock.at += srv.COLLECTOR_DOWN_WARN
    assert [f["severity"] for f in loops.loop4(clock())] == ["warn", "info"]


LOUD_FILES = {
    "the automation fire counts": ("automation_fires.json", b"{", "logbook read failed: JSONDecodeError"),
    "a torn override line": ("overrides.jsonl", b'{"when": "2026-09-', "logbook read failed: JSONDecodeError"),
    "a torn manual-action line": ("actions/2026-09-19.jsonl", b'{"at": "2026-', "action record unreadable: JSONDecodeError"),
}


@pytest.mark.parametrize(("rel", "content", "title"), list(LOUD_FILES.values()), ids=list(LOUD_FILES))
def test_another_loops_record_that_cannot_be_read_is_a_warning_every_night_and_stops_nothing(supervisor, tmp_path, rel, content, title):
    clock = Clock(local_at(3, 30, day=20))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / rel).write_bytes(content)
    # connected since the 18th, so the 19th is a complete day the action record reads
    (tmp_path / "gaps.jsonl").write_text(json.dumps({"from": "2026-09-17T00:00:00+00:00", "to": "2026-09-18T00:00:00+00:00", "reason": "start"}) + "\n")
    loops.tick()
    assert by_day(loops)["2026-09-20"]["outcome"] == "ran"
    assert any(f["severity"] == "warn" and f["title"].startswith(title) for f in loops.store.latest()["findings"])


# ------------------------------------------------------------------ round two: a store lost whole, the ledger's types, a westward zone, notices and the journal


def runs_spied(loops: srv.Loops) -> list[str | None]:
    made: list[str | None] = []
    real = loops._run

    def spy(slot_id=None, *rest):
        made.append(day_of(loops, slot_id))
        return real(slot_id, *rest)

    loops._run = spy
    return made


LOST = {
    "state and latest empty": {"state.json": b"", "latest.json": b""},
    "state missing, latest unreadable": {"state.json": None, "latest.json": b"{"},
    "all three empty": {"state.json": b"", "latest.json": b"", "history.json": b""},
    "all three missing, the findings stay": {"state.json": None, "latest.json": None, "history.json": None},
}


@pytest.mark.parametrize("files", list(LOST.values()), ids=list(LOST))
def test_a_store_lost_after_a_night_never_runs_outside_a_slot(supervisor, tmp_path, files):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    for name, content in files.items():
        if content is None:
            (tmp_path / name).unlink()
        else:
            (tmp_path / name).write_bytes(content)
    made = runs_spied(loops)
    for hour in (9, 14, 20):  # a power cut right after the night: the rest of the day runs nothing
        clock.at = local_at(hour, 0, day=19)
        loops.tick()
    assert made == []
    clock.at = local_at(3, 30, day=20)
    loops.tick()
    assert made == ["2026-09-20"]


def test_a_store_that_never_existed_is_a_new_install_and_runs_at_start(supervisor, tmp_path):
    loops = scheduled(supervisor, tmp_path, Clock(local_at(14, 0, day=19)))
    made = runs_spied(loops)
    loops.tick()
    assert made == ["2026-09-19"]


@pytest.mark.parametrize(("before", "change_at"), [("Asia/Tokyo", (2026, 11, 16, 13)), ("UTC", (2026, 11, 16, 22))], ids=["Tokyo to Chicago", "UTC corrected to Chicago"])
def test_a_westward_zone_change_covers_the_night_it_moved_later_and_runs_the_next(supervisor, tmp_path, zone, before, change_at):
    zone(before)
    start = dt.datetime(2026, 11, 16, 0, 0, tzinfo=dt.UTC)
    change = dt.datetime(*change_at, tzinfo=dt.UTC)
    clock = Clock(start)
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30")
    until = dt.datetime(2026, 11, 17, 23, 0, tzinfo=CHICAGO).astimezone(dt.UTC)
    _ran, at = drive(loops, clock, start, until, [(change, lambda: zone("America/Chicago"))])
    before_change = [t for t in at if t < change]
    assert len(before_change) == 1 and before_change[0].astimezone(ZoneInfo(before)).strftime("%d %H:%M") == "16 21:30"
    # Chicago's 16th comes within COVER_SPAN of that run: covered, on the page, not run twice; the 17th runs
    after = [t.astimezone(CHICAGO).strftime("%Y-%m-%d %H:%M") for t in at if t >= change]
    assert after == ["2026-11-17 21:30"], after
    assert kinds(loops) == ["covered"]


def test_a_notice_about_a_file_set_aside_survives_a_restart_on_a_quiet_day(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    (tmp_path / "latest.json").write_bytes(b"{")
    clock.at = local_at(14, 0, day=19)
    assert loops.store.latest() is None  # the page asks; nothing else is written that day
    again = scheduled(supervisor, tmp_path, clock)  # the add-on restarts
    missed = again.schedule()["missed"]
    assert [m["kind"] for m in missed] == ["unreadable"] and "latest.json" in missed[0]["detail"]
    clock.at = local_at(3, 30, day=20)
    again.tick()  # written with the night, once
    assert [m["kind"] for m in again.schedule()["missed"]] == ["unreadable"] and kinds(again) == ["unreadable"]


def test_a_torn_journal_line_does_not_swallow_the_next_runs_removal(tmp_path):
    loops = srv.Loops(options(), str(tmp_path), api=ZoneOnly())
    (tmp_path / "backup_sweep.jsonl").write_bytes(b'{"run": "2026-11-07T09:30:00+00:00", "backup_id": "x"')  # a full disk cut it short
    loops.journal_removal("2026-11-08T09:30:00+00:00", {"backup_id": "old2", "name": "pre-x", "date": "2026-11-01T00:00:00+00:00"})
    assert [e["backup_id"] for e in loops.removals_asked("2026-11-08T09:30:00+00:00")] == ["old2"]


def test_store_writes_reach_the_disk_before_they_replace_the_old_file(tmp_path, monkeypatch):
    import stat

    events = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        events.append(("fsync", "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"))
        real_fsync(fd)

    def replace(a, b):
        events.append(("replace", os.path.basename(b)))
        real_replace(a, b)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    srv.Store(str(tmp_path)).save_state({"last_run": "2026-09-19T08:30:00+00:00"})
    assert events == [("fsync", "file"), ("replace", "state.json"), ("fsync", "dir")]


def test_a_run_at_moved_later_after_the_night_ran_covers_the_night_at_its_new_time(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=20))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    loops.tick()
    loops.options["run_at"] = "23:00"
    made = runs_spied(loops)
    for at in (local_at(10, 0, day=20), local_at(10, 1, day=20), local_at(23, 0, day=20), local_at(23, 30, day=20), local_at(9, 0, day=21), local_at(23, 0, day=21)):
        clock.at = at
        loops.tick()
    # the 20th's 23:00 is within COVER_SPAN of its 03:30 run: covered; the 21st's runs. The 19th's 23:00 came before
    # the change, when it was no slot, and is not judged
    assert made == ["2026-09-21"] and kinds(loops) == ["covered"]


def test_a_slot_moved_later_does_not_judge_the_past_nights_again(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=17))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=16))
    for at in (local_at(3, 30, day=17), local_at(9, 0, day=18), local_at(3, 30, day=19), local_at(3, 30, day=20)):
        clock.at = at
        loops.tick()
    assert kinds(loops) == ["late"]  # the 18th
    before = dict(loops.store.state()["slots"])
    loops.options["run_at"] = "23:00"
    made = runs_spied(loops)
    for at in (local_at(4, 0, day=20), local_at(4, 1, day=20), local_at(12, 0, day=20)):
        clock.at = at
        loops.tick()
    # the nights judged under the old time keep their outcomes, and none is judged again under the new one
    assert made == [] and kinds(loops) == ["late"] and loops.store.state()["slots"] == before


def test_a_westward_zone_change_while_down_through_the_new_slot_covers_the_night(supervisor, tmp_path, zone):
    zone("Asia/Tokyo")
    clock = Clock(dt.datetime(2026, 11, 16, 21, 30, tzinfo=ZoneInfo("Asia/Tokyo")))
    loops = scheduled(supervisor, tmp_path, clock, run_at="21:30", last_run=clock() - dt.timedelta(days=1))
    made = runs_spied(loops)
    loops.tick()
    assert made == ["2026-11-16"]
    zone("America/Chicago")
    clock.at = dt.datetime(2026, 11, 16, 23, 0, tzinfo=CHICAGO)  # down from the change until after Chicago's 21:30
    loops.tick()
    # Chicago's 16th came 15 hours after Tokyo's run of that date: covered by it, whenever the change was seen
    assert made == ["2026-11-16"] and kinds(loops) == ["covered"]


def test_a_store_rebuilt_from_the_run_history_records_the_nights_since_its_last_run(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=16))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=15))
    loops.tick()
    # the add-on was paused three nights; state.json and latest.json were lost with it, history.json was not
    (tmp_path / "state.json").write_bytes(b"")
    (tmp_path / "latest.json").unlink()
    made = runs_spied(loops)
    clock.at = local_at(14, 0, day=19)
    loops.tick()
    late = [m for m in loops.store.state()["missed"] if m["kind"] == "late"]
    assert made == [] and len(late) == 1 and late[0]["count"] == 3, late


def test_a_collector_that_reconnects_counts_its_next_failure_from_that_failure(tmp_path):
    clock = Clock(NOW)
    c = srv.col.Collector(str(tmp_path), CHICAGO)
    stop = SteppedStop(clock, NOW + dt.timedelta(hours=2))
    dropped, connected = [], []

    class Down:
        def __enter__(self):
            if dropped:
                stop.set()
            raise OSError("Core restarting")

        def __exit__(self, *a):
            return False

    class Up:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def subscribe(self, kind):
            return 1

        def events(self, sub):
            connected.append((c.error, c.failing_since))
            clock.at += dt.timedelta(minutes=30)
            dropped.append(clock())
            raise ConnectionResetError("reset")

    sockets = iter([Down(), Up()])
    c.run(stop, lambda: next(sockets, Down()), clock)
    assert connected == [(None, None)]  # connected: nothing is failing
    assert c.failing_since == dropped[0].isoformat(timespec="seconds") and c.error == "OSError: Core restarting"


# ------------------------------------------------------------------ round three: one rule for moved slots, the loss boundary, the collector read once


@pytest.mark.parametrize("change_at", [(3, 35), (12, 0)], ids=["at 03:35", "at noon"])
def test_a_zone_corrected_from_utc_gives_the_same_outcome_whenever_it_is_saved(supervisor, tmp_path, zone, change_at):
    zone("UTC")
    start = dt.datetime(2026, 11, 16, 0, 0, tzinfo=dt.UTC)
    clock = Clock(start)
    loops = scheduled(supervisor, tmp_path, clock)
    change = dt.datetime(2026, 11, 16, *change_at, tzinfo=CHICAGO).astimezone(dt.UTC)
    until = dt.datetime(2026, 11, 17, 12, 0, tzinfo=CHICAGO).astimezone(dt.UTC)
    _ran, at = drive(loops, clock, start, until, [(change, lambda: zone("America/Chicago"))])
    # the 03:30 UTC run covers Chicago's 03:30 of that day, six hours later: never late, never run twice
    assert [t.isoformat() for t in at] == ["2026-11-16T03:30:00+00:00", "2026-11-17T09:30:00+00:00"], at
    assert kinds(loops) == ["covered"] and "covered by the run at 2026-11-15 21:30" in loops.schedule()["missed"][-1]["detail"]


def test_a_store_lost_at_a_restart_before_the_slot_runs_the_slot_when_core_answers_late(supervisor, tmp_path, zone, monkeypatch):
    zone("America/Chicago")
    clock = Clock(local_at(3, 30, day=18))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=17))
    loops.tick()
    for name in ("state.json", "latest.json", "history.json"):
        (tmp_path / name).unlink()  # the findings stay: the add-on has run here
    restart, answers = local_at(3, 20, day=19), local_at(3, 33, day=19)
    monkeypatch.setitem(SUPERVISOR, "/core/api/config", None)  # Core restarting with the host
    clock.at = restart
    again = scheduled(supervisor, tmp_path, clock)
    made = runs_spied(again)
    again.tick()
    clock.at = answers
    zone("America/Chicago")  # Core answers inside the 03:30 slot's window
    again.tick()
    # the loss was found at 03:20, so the slot settled as unknown is the 18th's; the 19th runs
    assert made == ["2026-09-19"], (made, kinds(again))


def test_a_reconnect_between_reads_of_the_collector_does_not_fail_the_nightly(tmp_path):
    class Racing(srv.col.Collector):
        """failing_since cleared by a reconnect on the run loop's thread just after its first read."""

        reads = 0

        @property
        def failing_since(self):
            self.reads += 1
            return self._since if self.reads == 1 else None

        @failing_since.setter
        def failing_since(self, value):
            self._since = value

    clock = Clock(NOW)
    loops = srv.Loops(options(), str(tmp_path), api=ZoneOnly(), now=clock)
    loops._collector = Racing(str(tmp_path), CHICAGO)
    loops._collector.error, loops._collector.failing_since = "ConnectionRefusedError: refused", (NOW - dt.timedelta(hours=1)).isoformat()
    out = loops.loop4(clock())
    assert [f["severity"] for f in out] == ["warn", "info"] and out[0]["title"].endswith("ConnectionRefusedError: refused")


# A property test of the scheduler against a reference model of its own. The add-on runs its real nightly path (the
# run log, the running mark, the commit, a failure, a death mid-run) with the checks that read Home Assistant stubbed,
# through random ticks, zone and run_at changes, restarts, store losses, Core outages, clock steps and manual runs,
# across daylight saving changes. The model places slots by its own arithmetic and keeps true time apart from the
# add-on's clock. It checks that no two nightly runs start within COVER_SPAN of true time, less any forward clock
# jump between them; that each nightly starts inside its slot's window; that under settled conditions every slot runs
# when its time comes unless a nightly ran within the span, and has an outcome after; and that no slot is settled twice
# while its ledger stands.

ZONES = ["UTC", "America/Chicago", "Asia/Tokyo", "America/Los_Angeles", "Europe/London"]
RUN_ATS = ["03:30", "23:00", "23:30", "01:30", "02:30", "21:30", "20:00"]
# days before each daylight saving change, and an evening start five minutes after a 23:30 slot in Chicago
STARTS = [
    dt.datetime(2026, 3, 5, tzinfo=dt.UTC),
    dt.datetime(2026, 3, 26, tzinfo=dt.UTC),
    dt.datetime(2026, 10, 22, tzinfo=dt.UTC),
    dt.datetime(2026, 10, 29, tzinfo=dt.UTC),
    dt.datetime(2026, 3, 5, 5, 35, tzinfo=dt.UTC),
]
STEP = st.one_of(
    st.tuples(st.just("wait"), st.integers(1, 30 * 60)),
    st.tuples(st.just("to_slot"), st.integers(0, 15)),
    st.tuples(st.just("to_slot"), st.integers(0, 15)),
    st.tuples(st.just("zone"), st.sampled_from(ZONES)),
    st.tuples(st.just("run_at"), st.sampled_from(RUN_ATS)),
    st.tuples(st.just("restart"), st.just(0)),
    st.tuples(st.just("lose"), st.sampled_from(["state", "state and latest", "all three"])),
    st.tuples(st.just("outage"), st.booleans()),
    st.tuples(st.just("clock_step"), st.integers(-6 * 60, 6 * 60)),
    st.tuples(st.just("manual"), st.just(0)),
    st.tuples(st.just("fail_next"), st.just(0)),
    st.tuples(st.just("die_next"), st.just(0)),
)
# How long after a setting change, a clock step or a store loss the model holds the add-on to every slot
SETTLED = dt.timedelta(hours=48)


def model_slot(zone: str, run_at: str, day: dt.date) -> dt.datetime:
    """`run_at` on `day` in `zone`, in UTC, from the offsets in force around that day: the one instant that shows that
    wall time, the first of two when a clock change repeats it, and for one a change skips, the wall time read at the
    offset before the change."""
    tz, (hh, mm) = ZoneInfo(zone), map(int, run_at.split(":"))
    wall = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=dt.UTC)
    midnight = dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC)
    offsets: list[dt.timedelta] = []
    for probe in (midnight - dt.timedelta(hours=14), midnight + dt.timedelta(hours=12), midnight + dt.timedelta(hours=36)):
        off = probe.astimezone(tz).utcoffset()
        if off not in offsets:
            offsets.append(off)
    shows = [wall - off for off in offsets if (wall - off).astimezone(tz).replace(tzinfo=dt.UTC) == wall]
    return min(shows) if shows else wall - offsets[0]


def model_latest(zone: str, run_at: str, clock: dt.datetime) -> dt.datetime:
    day = clock.astimezone(ZoneInfo(zone)).date()
    return max(s for d in range(-2, 2) if (s := model_slot(zone, run_at, day + dt.timedelta(days=d))) <= clock)


class Death(BaseException):
    """The add-on's process dying mid-run: nothing in it catches this."""


class Injected(Exception):
    """A check that raises, as the harness asked."""


class Rig(srv.Loops):
    """The real scheduler and nightly commit; the checks that read Home Assistant find nothing."""

    def loop7(self, now):
        return []

    def loop4(self, now):
        return []

    def network(self, prev):
        return [], None

    def backup_sweep(self, now):
        return []

    def send_summary(self, run):
        return None


class FakeCore:
    def __init__(self):
        self.zone, self.down = "America/Chicago", False

    def core(self, path):
        if self.down:
            raise OSError("Core restarting")
        return {"time_zone": self.zone}


class World:
    """The add-on's process, its clock and the record of what it did, against true time."""

    def __init__(self, data_dir: str, start: dt.datetime, installed: str, run_at: str):
        self.dir, self.core, self.run_at = data_dir, FakeCore(), run_at
        self.true, self.offset = start, dt.timedelta(0)
        self.clock = Clock(start)
        self.changed = self.stepped = self.lost = start - SETTLED  # the settings it starts with are no change
        self.ticked = dt.datetime.min.replace(tzinfo=dt.UTC)  # the first tick is the first in any window it is in
        self.runs: list[dict] = []
        self.events: list[tuple] = []  # ("settle", key, outcome), ("back",), ("lost",), ("ahead", by, true time)
        self.fail_next = self.die_next = False
        self.seeded: dt.datetime | None = None  # the 0.15.0 night's own time, which its ledger entry is kept at
        local = start.astimezone(CHICAGO)
        store = srv.Store(data_dir, now=self.clock)
        if installed == "0.14":  # 0.14 kept only its last run, here a manual run in an afternoon
            last = (local - dt.timedelta(days=1)).replace(hour=14, minute=0).isoformat(timespec="seconds")
            store.save_run({"ran_at": last, "findings": [], "counts": {}, "overrides": 0, "seconds": 0})
            store.save_state({"last_run": last})
        elif installed == "0.15.0":  # 0.15.0 ran at its run_at then, 01:00, and kept the night by local date
            last = local.replace(hour=1, minute=0)
            stamp = last.isoformat(timespec="seconds")
            store.save_run({"ran_at": stamp, "findings": [], "counts": {}, "overrides": 0, "seconds": 0})
            store.save_state({"last_run": stamp, "slots": {last.date().isoformat(): {"outcome": "ran", "at": stamp, "written": stamp}}})
            self.runs.append({"true": last.astimezone(dt.UTC), "kind": "nightly", "slot": None})
            self.seeded = last.astimezone(dt.UTC)
        self.start()
        self.tick()  # the scheduler ticks at once

    def start(self):
        self.loops = Rig(options(notify_target="", run_at=self.run_at), self.dir, api=self.core, now=self.clock)
        real_run, real_settle = self.loops._run, self.loops.settle

        def run(slot_id=None, kind=None):
            tz = self.loops._tz
            made = kind or ("nightly" if slot_id else "manual")
            r = {"true": self.true, "clock": self.clock(), "kind": made, "slot": slot_id, "zone": tz and tz.key, "run_at": self.loops.options["run_at"], "events": len(self.events)}
            self.runs.append(r)
            try:
                out = real_run(slot_id, kind)
            except Death:
                r["end"] = "interrupted"
                raise
            except Injected:
                r["end"] = "failed"
                raise
            r["end"] = "ran"
            return out

        def settle(state, slot_id, outcome, at, **extra):
            key = self.loops.slot_key(self.loops.slot_of(slot_id))
            if key not in state["slots"]:
                self.events.append(("settle", key, outcome))
            return real_settle(state, slot_id, outcome, at, **extra)

        self.loops._run, self.loops.settle = run, settle

    def checks(self, api, opts, state, now):
        if self.die_next:
            self.die_next = False
            raise Death
        if self.fail_next:
            self.fail_next = False
            raise Injected("a check raised")
        return [], dict(state)

    def advance(self, by: dt.timedelta):
        self.true += by
        self.clock.at = self.true + self.offset

    def act(self, what):
        try:
            what()
        except Death:
            self.start()  # the Supervisor starts the process again, and its scheduler ticks at once
            self.act(self.loops.tick)
        except Injected:
            pass  # a run that raised, as asked; it is on the page

    def settled(self) -> bool:
        tz = self.loops._tz
        return tz is not None and tz.key == self.core.zone and min(self.true - self.changed, self.true - self.stepped, self.true - self.lost) >= SETTLED

    def tick(self):
        before, self.ticked = self.ticked, self.clock()
        self.act(self.loops.tick)
        if not self.settled():
            return
        slot = model_latest(self.core.zone, self.run_at, self.clock())
        key = slot.isoformat(timespec="seconds")
        if before < slot and self.clock() - slot <= srv.SLOT_GRACE:
            # its first tick inside the window: it runs, unless a nightly started within the span of true time
            at = slot - self.offset
            near = [r for r in self.runs if r["kind"] in ("nightly", "first") and r["slot"] != key and abs(r["true"] - at) < srv.COVER_SPAN]
            assert near or any(r["slot"] == key and r["kind"] in ("nightly", "first") for r in self.runs), (key, self.runs[-3:])
        # it has its outcome, unless it came before the 0.15.0 night kept at its own time, under that version's run_at
        keys = sorted(self.loops.store.state().get("slots") or {})
        assert key in keys or (self.seeded is not None and slot <= self.seeded), (key, keys)

    def step(self, kind, arg):
        if kind == "wait":
            self.advance(dt.timedelta(minutes=arg))
        elif kind == "to_slot":
            tz = self.loops._tz.key if self.loops._tz else self.core.zone
            day = self.clock().astimezone(ZoneInfo(tz)).date()
            ahead = min(s for d in range(3) if (s := model_slot(tz, self.run_at, day + dt.timedelta(days=d))) > self.clock())
            self.advance(ahead - self.clock() + dt.timedelta(minutes=arg))
        elif kind == "zone":
            self.core.zone, self.changed = arg, self.true
        elif kind == "run_at":
            self.run_at = self.loops.options["run_at"] = arg
            self.changed = self.true
        elif kind == "restart":
            self.start()
        elif kind == "lose":
            for name in {"state": ["state.json"], "state and latest": ["state.json", "latest.json"], "all three": ["state.json", "latest.json", "history.json"]}[arg]:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(os.path.join(self.dir, name))
            self.events.append(("lost",))
            self.lost = self.true
        elif kind == "outage":
            self.core.down, self.changed = arg, self.true  # a zone read late is a change the model does not follow
        elif kind == "clock_step":
            self.offset += dt.timedelta(minutes=arg)
            self.clock.at = self.true + self.offset
            self.stepped = self.true
            self.events.append(("back",) if arg < 0 else ("ahead", dt.timedelta(minutes=arg), self.true))
        elif kind == "manual":
            self.act(self.loops.run_once)
        elif kind == "fail_next":
            self.fail_next = True
        elif kind == "die_next":
            self.die_next = True
        self.tick()


def check_world(w: World) -> None:
    nightly = [r for r in w.runs if r["kind"] in ("nightly", "first")]
    # each nightly starts inside the window of its slot, placed by the model in the zone and run_at the add-on knew
    for r in nightly:
        if r["kind"] == "nightly" and "clock" in r:
            slot = model_latest(r["zone"], r["run_at"], r["clock"])
            assert dt.timedelta(0) <= r["clock"] - slot <= srv.SLOT_GRACE and r["slot"] == slot.isoformat(timespec="seconds"), r
    # no two nightly runs start within COVER_SPAN of true time, less the forward clock jumps between them
    jumps = [(e[2], e[1]) for e in w.events if e[0] == "ahead"]
    for i, a in enumerate(nightly):
        for b in nightly[i + 1 :]:
            slack = sum((by for t, by in jumps if a["true"] <= t <= b["true"]), dt.timedelta(0))
            assert b["true"] - a["true"] >= srv.COVER_SPAN - slack, (a, b)
    # each nightly's slot has the outcome the run ended with, unless the store was lost after it
    slots = w.loops.store.state().get("slots") or {}
    for r in nightly:
        if r["slot"] in slots and "end" in r and not any(e[0] == "lost" for e in w.events[r["events"] :]):
            assert slots[r["slot"]]["outcome"] == r["end"], (r, slots[r["slot"]])
    # no slot is settled twice while its ledger stands
    seen: dict = {}
    for e in w.events:
        if e[0] in ("back", "lost"):
            seen = {}
        elif e[0] == "settle":
            assert e[1] not in seen, (e, seen.get(e[1]))
            seen[e[1]] = e[2]


@settings(max_examples=300, deadline=None, database=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(start=st.sampled_from(STARTS), installed=st.sampled_from(["fresh", "0.14", "0.15.0"]), run_at=st.sampled_from(RUN_ATS), steps=st.lists(STEP, min_size=1, max_size=40))
# the third review: a 03:30 UTC night that ran, then the zone corrected to Chicago at noon
@example(start=STARTS[3], installed="fresh", run_at="03:30", steps=[("zone", "UTC"), ("to_slot", 0), ("to_slot", 0), ("wait", 870), ("zone", "America/Chicago"), ("to_slot", 0)])
# the fourth review: a manual run that 0.14 kept as its last run covered the next night
@example(start=STARTS[0], installed="0.14", run_at="03:30", steps=[("to_slot", 0)])
# the fourth review: a 0.15.0 night run at 01:00, upgraded under a 23:30 run_at, kept the next night from running
@example(start=STARTS[0], installed="0.15.0", run_at="23:30", steps=[("to_slot", 0)])
@example(start=STARTS[4], installed="0.15.0", run_at="23:30", steps=[("wait", 30)])
# a 0.15.0 night at 01:00 covers a 20:00 run_at 19 hours later
@example(start=STARTS[0], installed="0.15.0", run_at="20:00", steps=[("to_slot", 0)])
# the fourth review: the clock stepped back an hour after the night ran, which ran it again
@example(start=STARTS[0], installed="0.15.0", run_at="03:30", steps=[("to_slot", 0), ("clock_step", -60), ("to_slot", 0)])
# a manual run in the afternoon between two nights covers neither
@example(start=STARTS[0], installed="fresh", run_at="03:30", steps=[("to_slot", 0), ("wait", 600), ("manual", 0), ("to_slot", 0)])
# the clock stepped back six hours after the night ran, then a run_at that falls before the run's reading: covered
@example(start=STARTS[0], installed="0.15.0", run_at="03:30", steps=[("to_slot", 0), ("clock_step", -360), ("run_at", "23:00"), ("to_slot", 0), ("to_slot", 0), ("to_slot", 0)])
# nights through a spring-forward with the slot in the skipped hour, and through a fall-back with it in the repeated one
@example(start=STARTS[0], installed="fresh", run_at="02:30", steps=[("to_slot", 0)] * 5)
@example(start=STARTS[3], installed="fresh", run_at="01:30", steps=[("to_slot", 0)] * 5)
def test_the_scheduler_keeps_to_its_reference_model(start, installed, run_at, steps):
    with tempfile.TemporaryDirectory() as d, mock.patch.object(srv.ov, "fetch_logbook", lambda *a: []):
        w = World(d, start, installed, run_at)
        with mock.patch.object(srv.checks, "run_all", w.checks):
            for kind, arg in steps:
                w.step(kind, arg)
            # the add-on stays up with Core answering until the last slot judged is past its grace
            w.core.down = False
            w.step("wait", 30)
        check_world(w)


def test_a_run_at_moved_earlier_after_the_night_ran_judges_nothing_until_its_next_time(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=20))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    loops.tick()
    loops.options["run_at"] = "01:00"
    made = runs_spied(loops)
    for at in (local_at(10, 0, day=20), local_at(10, 1, day=20), local_at(1, 0, day=21)):
        clock.at = at
        loops.tick()
    # the 20th's 01:00 came before the change, when it was no slot: not judged; the 21st's runs, 21.5 hours on
    assert made == ["2026-09-21"] and not kinds(loops)


def test_a_first_run_at_start_covers_the_next_slot_within_the_span(supervisor, tmp_path):
    clock = Clock(local_at(14, 0, day=19))
    loops = scheduled(supervisor, tmp_path, clock)
    made = runs_spied(loops)
    for at in (local_at(14, 0, day=19), local_at(3, 30, day=20), local_at(3, 30, day=21)):
        clock.at = at
        loops.tick()
    # the run at start, 13.5 hours before the 20th's slot, covers it; the 21st's runs
    assert made == ["2026-09-19", "2026-09-21"] and kinds(loops) == ["covered"]


def test_a_ledger_from_0_15_0_kept_by_local_date_is_read_and_repeats_no_night(supervisor, tmp_path):
    clock = Clock(local_at(3, 31, day=19))
    loops = scheduled(supervisor, tmp_path, clock)
    ran = local_at(3, 30, day=19).isoformat(timespec="seconds")
    loops.store.save_state({"last_run": ran, "slots": {"2026-09-19": {"outcome": "ran", "at": ran, "written": ran}}})
    made = runs_spied(loops)
    for at in (local_at(3, 31, day=19), local_at(3, 30, day=20)):
        clock.at = at
        loops.tick()
    assert made == ["2026-09-20"] and not kinds(loops)
    assert by_day(loops)["2026-09-19"] == {"outcome": "ran", "at": ran, "written": ran}


# ------------------------------------------------------------------ round four: one run log is the only record of what ran


@pytest.mark.parametrize("how", ["state lost after it", "a 0.14 state holding it"])
def test_a_manual_run_never_covers_the_next_night(supervisor, tmp_path, how):
    clock = Clock(local_at(3, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=18))
    loops.tick()
    clock.at = local_at(14, 0, day=19)
    loops.run_once()  # POST /api/run: not the nightly
    if how == "state lost after it":
        (tmp_path / "state.json").unlink()  # rebuilt from latest.json, which holds the manual run
    else:
        loops.store.save_state({"last_run": clock().isoformat(timespec="seconds")})
    made = runs_spied(loops)
    clock.at = local_at(3, 30, day=20)
    loops.tick()
    assert made == ["2026-09-20"], kinds(loops)


def test_a_0_15_0_ledger_upgraded_under_a_later_run_at_keeps_each_night_at_its_own_time(supervisor, tmp_path):
    clock = Clock(local_at(23, 30, day=19))
    loops = scheduled(supervisor, tmp_path, clock, run_at="23:30")
    ran = local_at(1, 0, day=19).isoformat(timespec="seconds")  # 0.15.0 ran the 19th at 01:00, its run_at then
    loops.store.save_state({"last_run": ran, "slots": {"2026-09-19": {"outcome": "ran", "at": ran, "written": ran}}})
    made = runs_spied(loops)
    loops.tick()
    # the 19th's 23:30 comes 22.5 hours after the 01:00 run: it runs, not 46.5 hours later
    assert made == ["2026-09-19"], kinds(loops)


def test_a_clock_stepped_back_after_the_night_ran_does_not_run_it_again(supervisor, tmp_path):
    clock = Clock(local_at(3, 30, day=20))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    made = runs_spied(loops)
    for at in (local_at(3, 30, day=20), local_at(2, 30, day=20), local_at(3, 30, day=20), local_at(3, 35, day=20)):
        clock.at = at  # NTP steps the clock back an hour after the run
        loops.tick()
    assert made == ["2026-09-20"], kinds(loops)


def test_the_collector_is_built_once_whatever_thread_asks_first(tmp_path, monkeypatch):
    meet = threading.Barrier(2, timeout=1)

    class Slow(srv.col.Collector):
        def __init__(self, *a):
            with contextlib.suppress(threading.BrokenBarrierError):
                meet.wait()  # both threads inside the build at once, when nothing keeps the second out
            super().__init__(*a)

    monkeypatch.setattr(srv.col, "Collector", Slow)
    loops = srv.Loops(options(), str(tmp_path), api=ZoneOnly())
    got = []
    threads = [threading.Thread(target=lambda: got.append(loops.collector)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(got) == 2 and got[0] is got[1] is loops.collector


@pytest.mark.parametrize("end", ["failed", "interrupted"])
def test_a_night_that_did_not_finish_keeps_its_outcome_when_the_clock_steps_back(supervisor, tmp_path, monkeypatch, end):
    clock = Clock(local_at(3, 30))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))

    def stop(now):
        raise ZeroDivisionError if end == "failed" else Crash

    monkeypatch.setattr(srv.Loops, "loop4", lambda self, now: stop(now))
    with contextlib.suppress(ZeroDivisionError, Crash):
        loops.tick()
    loops = scheduled(supervisor, tmp_path, clock)  # a restart, as after a process that died
    loops.tick()
    assert by_day(loops)["2026-09-20"]["outcome"] == end
    # the clock steps back an hour, and reaches the slot again
    for at in (local_at(2, 30), local_at(3, 30), local_at(3, 35)):
        clock.at = at
        loops.tick()
    assert runs_made(loops) == 0 and by_day(loops)["2026-09-20"]["outcome"] == end and kinds(loops) == [end]


GOOD_RUN = local_at(13, 0, day=19)
BAD_RUN_LINES = {
    "a list": b"[]",
    "a number": b"0",
    "a string": b'""',
    "a start that is a number": b'{"started": 5, "kind": "nightly"}',
    "a start without an offset": b'{"started": "2026-09-19T13:00:00", "kind": "nightly"}',
    "no start": b'{"kind": "nightly"}',
    "a clock reading that is not a time": json.dumps({"started": GOOD_RUN.isoformat(), "kind": "nightly", "clock_read": "x"}).encode(),
    "a torn line": b'{"started": "2026-09-1',
    "bytes that are not text": b"\xff\xfe\x00",
}


@pytest.mark.parametrize("line", list(BAD_RUN_LINES.values()), ids=list(BAD_RUN_LINES))
def test_a_run_log_line_that_cannot_be_read_is_passed_over_and_the_rest_still_cover(supervisor, tmp_path, line):
    clock = Clock(local_at(14, 0, day=19))
    loops = scheduled(supervisor, tmp_path, clock)
    ran = local_at(3, 30, day=19).isoformat(timespec="seconds")
    # a 0.15.0 ledger, so the upgrade reads the log too, and a nightly at 13:00 the log holds between bad lines
    loops.store.save_state({"last_run": ran, "slots": {"2026-09-19": {"outcome": "ran", "at": ran, "written": ran}}})
    good = json.dumps({"started": GOOD_RUN.isoformat(timespec="seconds"), "kind": "nightly", "slot": None}).encode()
    (tmp_path / srv.RUN_LOG).write_bytes(line + b"\n" + good + b"\n" + line)
    made = runs_spied(loops)
    for at in (local_at(14, 0, day=19), local_at(3, 30, day=20), local_at(3, 30, day=21)):
        clock.at = at
        loops.tick()
    # the 20th comes 14.5 hours after the run at 13:00: covered; the 21st runs
    assert made == ["2026-09-21"] and kinds(loops) == ["covered"]


@pytest.mark.parametrize(("run_at", "made", "missed"), [("23:30", ["2026-09-19", "2026-09-20"], ["interrupted"]), ("20:00", ["2026-09-20"], ["interrupted", "covered"])])
def test_a_0_15_0_run_that_did_not_finish_is_placed_at_its_own_start(supervisor, tmp_path, run_at, made, missed):
    clock = Clock(local_at(10, 0, day=19))
    loops = scheduled(supervisor, tmp_path, clock, run_at=run_at)
    before = local_at(1, 0, day=18).isoformat(timespec="seconds")
    started = local_at(1, 0, day=19).isoformat(timespec="seconds")
    # 0.15.0 at 01:00 ran the 18th and died running the 19th, each named by local date; the update sets a new run_at
    loops.store.save_state({"last_run": before, "slots": {"2026-09-18": {"outcome": "ran", "at": before, "written": before}}, "running": {"started": started, "slot": "2026-09-19"}})
    runs = runs_spied(loops)
    hh, mm = map(int, run_at.split(":"))
    for at in (local_at(10, 0, day=19), local_at(hh, mm, day=19), local_at(hh, mm, day=20)):
        clock.at = at
        loops.tick()
    # the run that died is the 19th's 01:00 night, interrupted, and covers what is within 20 hours of it: 20:00, not 23:30
    assert loops.store.state()["slots"][loops.slot_key(local_at(1, 0, day=19))]["outcome"] == "interrupted"
    assert runs == made and kinds(loops) == missed


def test_the_run_log_keeps_its_newest_lines(supervisor, tmp_path):
    clock = Clock(local_at(3, 30))
    loops = scheduled(supervisor, tmp_path, clock, last_run=local_at(3, 30, day=19))
    first = local_at(3, 30, day=19) - dt.timedelta(days=srv.RUN_LOG_KEPT)
    lines = [{"started": (first + dt.timedelta(days=n)).isoformat(timespec="seconds"), "kind": "manual", "slot": None} for n in range(srv.RUN_LOG_KEPT + 5)]
    (tmp_path / srv.RUN_LOG).write_text("".join(json.dumps(e) + "\n" for e in lines))
    loops.tick()
    kept = [json.loads(line) for line in (tmp_path / srv.RUN_LOG).read_text().splitlines()]
    # pruned to the newest RUN_LOG_KEPT when read, then the night's own line
    assert len(kept) == srv.RUN_LOG_KEPT + 1 and kept[0] == lines[5] and kept[-1]["kind"] == "nightly"
