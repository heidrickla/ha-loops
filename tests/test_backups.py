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
import test_loops
from test_loops import FakeSupervisor, options

# The fake Supervisor, shared with the main suite.
supervisor = test_loops.supervisor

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


def info(store, agent_errors=None):
    return {"backups": list(store), "agent_errors": agent_errors or {}}


def test_the_plan_removes_only_old_local_non_automatic_backups_oldest_first():
    p = backups.plan(info(STORE), 3, NOW)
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
    store = [STORE[0], backup("f", "manual-custom", 5, automatic=False), backup("n", "cli", 6, automatic=None)]
    assert ids(backups.plan(info(store), 3, NOW)["remove"]) == ["n", "f"]


def test_a_keep_name_is_read_without_case_or_leading_space():
    store = [STORE[0], backup("a", "Keep-x", 9), backup("b", " keep-y", 9)]
    assert ids(backups.plan(info(store), 3, NOW)["remove"]) == []


def test_ages_compare_across_offsets():
    # 4 days old, written in Chicago time
    when = (NOW - dt.timedelta(days=4)).astimezone(dt.timezone(dt.timedelta(hours=-6))).isoformat()
    row = {**backup("o", "pre-x", 0), "date": when}
    assert backups.plan(info([STORE[0], row]), 3, NOW)["remove"][0]["age_days"] == 4.0


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("date", "2026-11-01T00:00:00", "unreadable: date unreadable (date without an offset)"),
        ("date", None, "unreadable: date unreadable"),
        ("date", "yesterday", "unreadable: date unreadable"),
        ("backup_id", None, "unreadable: no backup id"),
        ("agents", None, "unreadable: agents unreadable"),
        ("agents", {"hassio.local": 5}, "unreadable: agents unreadable"),
    ],
)
def test_an_unreadable_backup_is_kept_and_the_rest_are_planned(field, value, reason):
    odd = {**backup("odd", "pre-odd", 30), field: value}
    p = backups.plan(info([STORE[0], odd, backup("old", "pre-x", 10)]), 3, NOW)
    assert ids(p["remove"]) == ["old"]
    assert next(r for r in p["kept"] if r["name"] == "pre-odd")["reason"].startswith(reason)
    odd.pop(field)
    p = backups.plan(info([STORE[0], odd]), 3, NOW)
    assert p["remove"] == [] and p["kept"][1]["reason"].startswith("unreadable")


@pytest.mark.parametrize(
    "automatics",
    [
        [],  # none at all, as when Core stops marking them
        [backup("a", "Automatic backup", 2.5, OFFSITE, automatic=True)],  # too old
        [backup("a", "Automatic backup", 0.5, LOCAL, automatic=True)],  # never left the VM
        [backup("a", "Automatic backup", -1, OFFSITE, automatic=True)],  # dated in the future
    ],
)
def test_without_a_recent_offsite_automatic_backup_nothing_is_removed(automatics):
    p = backups.plan(info([*automatics, backup("old", "pre-x", 10)]), 3, NOW)
    assert p["refused"] == "no automatic backup from the last 2 days reached a location off the VM"


def test_while_a_location_fails_to_answer_nothing_is_removed():
    # A location that did not answer lists none of its copies, so a backup it holds would look local only.
    p = backups.plan(info(STORE, {"cloud.cloud": "timeout"}), 3, NOW)
    assert p["refused"] == "backup locations failed to answer: cloud.cloud"


class FakeWs:
    def __init__(self, store, refuse=(), delete_errors=(), agent_errors=None):
        self.store = list(store)
        self.refuse = set(refuse)
        self.delete_errors = set(delete_errors)
        self.agent_errors = agent_errors
        self.calls = []

    def call(self, kind, **kw):
        self.calls.append((kind, kw))
        if kind == "backup/info":
            return info(self.store, self.agent_errors)
        assert kind == "backup/delete" and set(kw) == {"backup_id"}
        if kw["backup_id"] in self.refuse:
            raise RuntimeError("backup/delete: not_found")
        if kw["backup_id"] in self.delete_errors:
            return {"agent_errors": {"hassio.local": "busy"}}
        self.store = [b for b in self.store if b["backup_id"] != kw["backup_id"]]
        return {"agent_errors": {}}

    def slugs(self):
        return [b["backup_id"] for b in self.store]


def deletes(ws):
    return [c[1]["backup_id"] for c in ws.calls if c[0] == "backup/delete"]


def test_the_sweep_removes_each_backup_by_its_own_id_and_names_it():
    ws = FakeWs(STORE)
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert [c for c in ws.calls if c[0] == "backup/delete"] == [("backup/delete", {"backup_id": "old2"}), ("backup/delete", {"backup_id": "old1"})]
    assert len(out) == 1 and out[0]["severity"] == "info"
    assert out[0]["title"] == "Backup sweep removed 2 over 3 days old (4.0 GB): addon_local_loops_0.13.2, pre-core-2026.11.0"
    assert set(ws.slugs()) == {"auto1", "auto0", "fresh", "edge", "keep", "cloud"}


def test_every_removal_not_proven_is_named_in_a_warning():
    ws = FakeWs([*STORE, backup("busy", "pre-busy", 5)], refuse={"old1"}, delete_errors={"busy"})
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert [f["severity"] for f in out] == ["info", "warn"]
    assert out[0]["title"].endswith(": addon_local_loops_0.13.2")
    assert out[1]["title"] == "Backup sweep did not prove 2 removed: pre-busy, pre-core-2026.11.0"
    assert out[1]["detail"] == "pre-busy (busy): location errors: hassio.local; pre-core-2026.11.0 (old1): RuntimeError: backup/delete: not_found"


def test_a_delete_that_answers_success_while_the_backup_stays_listed_is_a_warning():
    ws = FakeWs(STORE)
    out = backups.sweep(ws, lambda: ["old2", "old1"] if not deletes(ws) else ["old2"], 3, NOW)
    assert [f["severity"] for f in out] == ["info", "warn"]
    assert out[1]["detail"] == "addon_local_loops_0.13.2 (old2): still listed"


def test_a_backup_the_supervisor_does_not_list_is_not_deleted():
    ws = FakeWs(STORE)
    out = backups.sweep(ws, lambda: [s for s in ws.slugs() if s != "old1"], 3, NOW)
    assert deletes(ws) == ["old2"]
    assert out[1]["detail"] == "pre-core-2026.11.0 (old1): not in the Supervisor's list"


def test_a_list_that_cannot_be_read_after_the_deletes_leaves_them_named_and_unconfirmed():
    ws = FakeWs(STORE)

    def slugs():
        if deletes(ws):
            raise TimeoutError("timed out")
        return ws.slugs()

    out = backups.sweep(ws, slugs, 3, NOW)
    assert deletes(ws) == ["old2", "old1"]
    assert [f["severity"] for f in out] == ["warn"]
    assert out[0]["title"] == "Backup sweep did not prove 2 removed: addon_local_loops_0.13.2, pre-core-2026.11.0"
    assert "removal unconfirmed: the Supervisor's list could not be read (TimeoutError: timed out)" in out[0]["detail"]


def test_a_list_that_cannot_be_read_before_the_deletes_deletes_nothing():
    ws = FakeWs(STORE)

    def slugs():
        raise KeyError("backups")

    with pytest.raises(KeyError):
        backups.sweep(ws, slugs, 3, NOW)
    assert deletes(ws) == []


def test_a_refused_sweep_removes_nothing_and_warns():
    ws = FakeWs([backup("old", "pre-x", 10)])
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert [c[0] for c in ws.calls] == ["backup/info"]
    assert out[0]["severity"] == "warn" and out[0]["title"].startswith("Backup sweep removed nothing: no automatic backup")
    ws = FakeWs(STORE, agent_errors={"cloud.cloud": "timeout"})
    out = backups.sweep(ws, ws.slugs, 3, NOW)
    assert deletes(ws) == [] and out[0]["title"] == "Backup sweep removed nothing: backup locations failed to answer: cloud.cloud"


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


def test_the_nightly_run_sweeps_only_when_the_option_is_set_and_summarises_it(supervisor, tmp_path):
    ws = FakeWs(STORE)
    off = srv.Loops(options(), str(tmp_path / "off"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    off.socket = socket_over(ws)
    assert off.backup_sweep(NOW) == [] and ws.calls == []
    assert off.optional()["backup_sweep"] == "off"

    on = srv.Loops(options(backup_sweep_days=3), str(tmp_path / "on"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    on.socket = socket_over(ws)
    on.backup_slugs = ws.slugs
    assert on.optional()["backup_sweep"] == "on"
    run = on.run_once()
    swept = [f for f in run["findings"] if f["check"] == "backup_sweep"]
    assert len(swept) == 1 and swept[0]["title"].startswith("Backup sweep removed 2 over 3 days old")
    assert [c[1]["backup_id"] for c in ws.calls if c[0] == "backup/delete"] == ["old2", "old1"]
    message = FakeSupervisor.posted[-1][1]["message"]
    assert f"- {swept[0]['title']}" in message


def test_a_sweep_that_cannot_reach_core_is_a_warning(supervisor, tmp_path):
    class Down:
        def __enter__(self):
            raise OSError("connection refused")

        def __exit__(self, *a):
            return False

    loops = srv.Loops(options(backup_sweep_days=3), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.socket = Down
    assert loops.backup_sweep(NOW)[0]["title"] == "Backup sweep failed: OSError: connection refused"


def test_the_dry_run_endpoint_lists_the_plan_and_removes_nothing(supervisor, tmp_path):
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


def test_a_supervisor_list_without_slugs_stops_the_sweep_before_any_delete(supervisor, tmp_path):
    # The fake Supervisor's backups carry no slug: the list cannot be read, so nothing is deleted.
    ws = FakeWs(STORE)
    loops = srv.Loops(options(backup_sweep_days=3), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.socket = socket_over(ws)
    assert loops.backup_sweep(NOW)[0]["title"] == "Backup sweep failed: KeyError: 'slug'"
    assert deletes(ws) == []


# ------------------------------------------------------------------ the keep rules at their boundaries, and a sweep stopped partway

SECOND = 1 / 86400


@pytest.mark.parametrize(("days_old", "removed"), [(3 - 60 * SECOND, False), (3 - SECOND, False), (3, True), (3 + SECOND, True)], ids=["a minute under", "a second under", "exactly", "a second over"])
def test_a_backup_is_removed_only_once_it_is_the_full_number_of_days_old(days_old, removed):
    p = backups.plan(info([STORE[0], backup("b", "pre-b", days_old)]), 3, NOW)
    assert ids(p["remove"]) == (["b"] if removed else [])


@pytest.mark.parametrize(
    ("days_old", "fresh"),
    [(2, True), (2 + 60 * SECOND, False), (2 + 6 * 60 * SECOND, False), (0, True), (-60 * SECOND, False)],
    ids=["two days", "a minute over", "six minutes over", "now", "a minute ahead"],
)
def test_the_fresh_automatic_backup_rule_holds_at_its_edges(days_old, fresh):
    p = backups.plan(info([backup("a", "Automatic backup", days_old, OFFSITE, automatic=True), backup("old", "pre-x", 10)]), 3, NOW)
    assert (p["refused"] is None) == fresh, p["refused"]


class StopAt(FakeWs):
    """A process stopped (BaseException, as a kill is) inside the nth delete."""

    def __init__(self, store, nth):
        super().__init__(store)
        self.nth = nth

    def call(self, kind, **kw):
        if kind == "backup/delete" and len(deletes(self)) + 1 == self.nth:
            self.calls.append((kind, kw))
            raise test_loops.Crash
        return super().call(kind, **kw)


def test_a_sweep_stopped_partway_names_what_it_had_begun_removing(supervisor, tmp_path):
    ws = StopAt(STORE, nth=2)
    loops = srv.Loops(options(backup_sweep_days=3, notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    loops.socket = socket_over(ws)
    loops.backup_slugs = ws.slugs
    with pytest.raises(test_loops.Crash):
        loops.run_once()
    assert ws.slugs().count("old2") == 0 and "old1" in ws.slugs()
    again = srv.Loops(options(backup_sweep_days=3, notify_target=""), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    with again.exclusive():
        pass
    (note,) = again.store.state()["missed"]
    assert note["kind"] == "interrupted"
    assert "addon_local_loops_0.13.2 (old2)" in note["detail"] and "pre-core-2026.11.0 (old1)" in note["detail"], note["detail"]


def test_a_night_skipped_or_after_a_stopped_run_deletes_nothing_and_the_next_slot_sweeps_once(supervisor, tmp_path):
    ws = FakeWs(STORE)
    start = NOW - dt.timedelta(hours=8)
    clock = test_loops.Clock(start)
    loops = srv.Loops(options(backup_sweep_days=3, notify_target="", run_at="09:30"), str(tmp_path), api=checks.Api("test-token", base=supervisor), now=clock)
    loops.socket = socket_over(ws)
    loops.backup_slugs = ws.slugs
    zone = test_loops.ha_zone()
    slot = dt.datetime.combine(NOW.astimezone(zone).date(), dt.time(9, 30), zone)
    # a pause over the slot, then a wake: the night is recorded late, nothing is deleted
    ran, _ = test_loops.drive(loops, clock, start, slot + dt.timedelta(minutes=40), [(slot - dt.timedelta(hours=2), test_loops.to(clock, slot + dt.timedelta(minutes=30)))])
    assert ran == [] and ws.calls == [] and test_loops.kinds(loops) == ["late"]
    # a run left running at the next slot: recorded, not resumed, nothing deleted
    nxt = slot + dt.timedelta(days=1)
    loops.store.save_state({**loops.store.state(), "running": {"started": nxt.isoformat(timespec="seconds"), "slot": nxt.date().isoformat()}})
    ran, _ = test_loops.drive(loops, clock, nxt + dt.timedelta(minutes=2), nxt + dt.timedelta(hours=1), seed=False)
    assert ran == [] and ws.calls == []
    # the slot after runs once and sweeps once
    ran, _ = test_loops.drive(loops, clock, nxt + dt.timedelta(hours=20), nxt + dt.timedelta(days=1, hours=2), seed=False)
    assert ran == [(nxt + dt.timedelta(days=1)).date().isoformat()] and [c[0] for c in ws.calls].count("backup/info") == 1


def test_a_removal_that_cannot_be_journaled_is_not_asked_and_those_made_are_still_named():
    ws = FakeWs(STORE)
    journal = []

    def begun(row):
        if journal:
            raise OSError("no space left on device")
        journal.append(row["backup_id"])

    out = backups.sweep(ws, ws.slugs, 3, NOW, begun)
    assert deletes(ws) == ["old2"] and [f["severity"] for f in out] == ["info", "warn"]
    assert out[0]["title"].endswith(": addon_local_loops_0.13.2")
    assert out[1]["detail"] == "pre-core-2026.11.0 (old1): not asked: the removal could not be journaled (OSError: no space left on device)"


def test_the_sweep_deletes_nothing_while_the_supervisor_says_the_clock_is_not_synced(supervisor, tmp_path, monkeypatch):
    """A backup's age is read from the clock, so a clock the Supervisor reports unsynced removes nothing."""
    ws = FakeWs(STORE)
    on = srv.Loops(options(backup_sweep_days=3), str(tmp_path / "on"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    on.socket = socket_over(ws)
    on.backup_slugs = ws.slugs
    monkeypatch.setitem(test_loops.SUPERVISOR, "/host/info", {"disk_used": 44.0, "disk_total": 50.0, "dt_synchronized": False})
    found = on.backup_sweep(NOW)
    assert [c for c in ws.calls if c[0] == "backup/delete"] == []
    assert len(found) == 1 and found[0]["severity"] == "warn" and "not synced" in found[0]["title"]
    monkeypatch.setitem(test_loops.SUPERVISOR, "/host/info", {"disk_used": 44.0, "disk_total": 50.0, "dt_synchronized": True})
    assert on.backup_sweep(NOW)[0]["title"].startswith("Backup sweep removed 2 over 3 days old")


def test_the_sweep_ages_backups_on_a_reading_taken_after_its_clock_check(supervisor, tmp_path, monkeypatch):
    """A manual run takes its reading at its start; a clock stepped right during the run must not age backups on the
    old reading. 12 hours ahead, the stale reading would remove a backup that is not yet 3 days old."""
    ws = FakeWs(STORE)
    on = srv.Loops(options(backup_sweep_days=3), str(tmp_path / "on"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    on.socket = socket_over(ws)
    on.backup_slugs = ws.slugs
    stale = NOW + dt.timedelta(days=30)
    on.backup_sweep(stale)
    removed = [c[1]["backup_id"] for c in ws.calls if c[0] == "backup/delete"]
    assert removed == ["old2", "old1"]


def test_a_manual_run_while_the_clock_is_not_synced_removes_no_backup(supervisor, tmp_path, monkeypatch):
    ws = FakeWs(STORE)
    on = srv.Loops(options(backup_sweep_days=3), str(tmp_path / "on"), api=checks.Api("test-token", base=supervisor), now=lambda: NOW)
    on.socket = socket_over(ws)
    on.backup_slugs = ws.slugs
    monkeypatch.setitem(test_loops.SUPERVISOR, "/host/info", {"disk_used": 44.0, "disk_total": 50.0, "dt_synchronized": False})
    run = on.run_once()
    assert [c for c in ws.calls if c[0] == "backup/delete"] == []
    assert any(f["check"] == "backup_sweep" and "not synced" in f["title"] for f in run["findings"])
