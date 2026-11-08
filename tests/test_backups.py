"""The backup sweep: which backups it removes and keeps, its refusal, removal by id with confirmation
against the Supervisor's list, and its place in the nightly run, the summary and the dry run."""

from __future__ import annotations

import datetime as dt
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "loops"))
import backups
import checks
import server as srv
from test_loops import FakeSupervisor, options, supervisor  # noqa: F401  (the fixture)

NOW = dt.datetime(2026, 11, 8, 9, 30, tzinfo=dt.UTC)
LOCAL = {"hassio.local": {"protected": False, "size": 2_000_000_000}}
OFFSITE = {"hassio.local": {"size": 2_000_000_000}, "cloud.cloud": {"size": 2_000_000_000}, "google_drive.x": {"size": 2_000_000_000}}


def backup(backup_id: str, name: str, days_old: float, agents=LOCAL, automatic=None) -> dict:
    date = (NOW - dt.timedelta(days=days_old)).isoformat()
    return {"backup_id": backup_id, "name": name, "date": date, "agents": agents, "with_automatic_settings": automatic}


STORE = [
    backup("auto1", "Automatic backup 2026.11.0", 0.9, OFFSITE, automatic=True),
    backup("auto0", "Automatic backup 2026.11.0", 20, OFFSITE, automatic=True),
    backup("old1", "pre-core-2026.11.0", 4),
    backup("old2", "addon_local_loops_0.13.2", 10),
    backup("fresh", "agent-memory-before-0.21.0", 0.3),
    backup("edge", "just-under", 2.99),
    backup("keep", "keep-before-finds-releases", 40),
    backup("cloud", "uploaded-by-hand", 30, OFFSITE),
]


def ids(rows):
    return [r["backup_id"] for r in rows]


def test_the_plan_removes_only_old_local_non_automatic_backups_oldest_first():
    p = backups.plan(STORE, 3, NOW)
    assert p["refused"] is None
    assert ids(p["remove"]) == ["old2", "old1"]
    reasons = {r["backup_id"]: r["reason"] for r in p["kept"]}
    assert reasons == {
        "auto0": "automatic",
        "auto1": "automatic",
        "keep": "keep- name",
        "cloud": "a copy off the VM",
        "edge": "under 3 days old",
        "fresh": "under 3 days old",
    }
    assert p["remove"][0]["size"] == 2_000_000_000 and p["remove"][0]["agents"] == ["hassio.local"]


def test_an_automatic_settings_value_other_than_true_is_not_automatic():
    # Core reports null for a backup made outside it (the ha CLI) and false for a custom manual one.
    store = [STORE[0], backup("f", "manual-custom", 5, automatic=False), backup("n", "cli", 5, automatic=None)]
    assert ids(backups.plan(store, 3, NOW)["remove"]) == ["f", "n"]


@pytest.mark.parametrize(
    "automatics",
    [
        [],  # none at all, as when Core stops marking them
        [backup("a", "Automatic backup", 2.5, OFFSITE, automatic=True)],  # too old
        [backup("a", "Automatic backup", 0.5, LOCAL, automatic=True)],  # never left the VM
    ],
)
def test_without_a_recent_offsite_automatic_backup_nothing_is_removed(automatics):
    p = backups.plan([*automatics, backup("old", "pre-x", 10)], 3, NOW)
    assert p["refused"] == "no automatic backup from the last 2 days reached a location off the VM"


class FakeWs:
    def __init__(self, store, refuse=()):
        self.store = list(store)
        self.refuse = set(refuse)
        self.calls = []

    def call(self, kind, **kw):
        self.calls.append((kind, kw))
        if kind == "backup/info":
            return {"backups": list(self.store), "agent_errors": {}}
        assert kind == "backup/delete" and set(kw) == {"backup_id"}
        if kw["backup_id"] in self.refuse:
            raise RuntimeError("backup/delete: not_found")
        self.store = [b for b in self.store if b["backup_id"] != kw["backup_id"]]
        return {"agent_errors": {}}

    def slugs(self):
        return [b["backup_id"] for b in self.store]


def test_the_sweep_removes_each_backup_by_its_own_id_and_names_it():
    ws = FakeWs(STORE)
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert [c for c in ws.calls if c[0] == "backup/delete"] == [("backup/delete", {"backup_id": "old2"}), ("backup/delete", {"backup_id": "old1"})]
    assert len(out) == 1 and out[0]["severity"] == "info"
    assert out[0]["title"] == "Backup sweep removed 2 over 3 days old (4.0 GB): addon_local_loops_0.13.2, pre-core-2026.11.0"
    assert set(ws.slugs()) == {"auto1", "auto0", "fresh", "edge", "keep", "cloud"}


def test_a_backup_still_listed_after_removal_is_a_warning():
    ws = FakeWs(STORE, refuse={"old1"})
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert [f["severity"] for f in out] == ["info", "warn"]
    assert out[1]["title"] == "Backup sweep could not remove 1"
    assert out[1]["detail"] == "pre-core-2026.11.0 (old1): RuntimeError: backup/delete: not_found"
    # a delete that answers success while the Supervisor still lists the backup is caught the same way
    ws = FakeWs(STORE)
    out = backups.sweep(ws, lambda: ["old2"], 3, NOW)
    assert out[1]["detail"] == "addon_local_loops_0.13.2 (old2): still listed"


def test_a_refused_sweep_removes_nothing_and_warns():
    ws = FakeWs([backup("old", "pre-x", 10)])
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert [c[0] for c in ws.calls] == ["backup/info"]
    assert out[0]["severity"] == "warn" and out[0]["title"].startswith("Backup sweep removed nothing: no automatic backup")


def test_nothing_old_enough_is_silent():
    ws = FakeWs([*STORE[:1], backup("fresh", "x", 1)])
    assert backups.sweep(ws, ws.slugs, 3, NOW) == []


def test_many_removals_name_five_in_the_title():
    store = [STORE[0], *(backup(f"b{i}", f"pre-{i}", 10 + i) for i in range(7))]
    ws = FakeWs(store)
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert out[0]["title"].endswith("pre-6, pre-5, pre-4, pre-3, pre-2 and 2 more")
    assert len(out[0]["value"]) == 7


def socket_over(ws):
    class Ctx:
        def __enter__(self):
            return ws

        def __exit__(self, *a):
            return False

    return Ctx


def test_the_nightly_run_sweeps_only_when_the_option_is_set_and_summarises_it(supervisor, tmp_path):  # noqa: F811
    ws = FakeWs(STORE)
    off = srv.Loops(options(), str(tmp_path / "off"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    off.socket = socket_over(ws)
    assert off.backup_sweep(NOW) == [] and ws.calls == []
    assert off.optional()["backup_sweep"] == "off"

    on = srv.Loops(options(backup_sweep_days=3), str(tmp_path / "on"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    on.socket = socket_over(ws)
    assert on.optional()["backup_sweep"] == "on"
    run = on.run_once()
    swept = [f for f in run["findings"] if f["check"] == "backup_sweep"]
    assert len(swept) == 1 and swept[0]["title"].startswith("Backup sweep removed 2 over 3 days old")
    assert [c[1]["backup_id"] for c in ws.calls if c[0] == "backup/delete"] == ["old2", "old1"]
    message = FakeSupervisor.posted[-1][1]["message"]
    assert f"- {swept[0]['title']}" in message


def test_a_sweep_that_cannot_reach_core_is_a_warning(supervisor, tmp_path):  # noqa: F811
    class Down:
        def __enter__(self):
            raise OSError("connection refused")

        def __exit__(self, *a):
            return False

    loops = srv.Loops(options(backup_sweep_days=3), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.socket = Down
    assert loops.backup_sweep(NOW)[0]["title"] == "Backup sweep failed: OSError: connection refused"


def test_the_dry_run_endpoint_lists_the_plan_and_removes_nothing(supervisor, tmp_path):  # noqa: F811
    ws = FakeWs(STORE)
    loops = srv.Loops(options(), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.socket = socket_over(ws)
    http = srv.serve(loops, 0, host="127.0.0.1", fixed_peers=("127.0.0.1",))
    base = f"http://127.0.0.1:{http.server_address[1]}/api/backup_sweep.json"
    try:
        with urllib.request.urlopen(base) as resp:
            doc = json.loads(resp.read())
        assert doc["enabled"] is False and doc["days"] == 3 and ids(doc["remove"]) == ["old2", "old1"]
        with urllib.request.urlopen(base + "?days=30") as resp:
            assert ids(json.loads(resp.read())["remove"]) == []
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(base + "?days=0")
        assert err.value.code == 400
        assert all(c[0] == "backup/info" for c in ws.calls)
        loops.socket = socket_over(None)  # a read that fails must not look like an empty plan
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(base)
        assert err.value.code == 502
    finally:
        http.shutdown()
