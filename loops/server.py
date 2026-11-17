"""Loops: the recurring improvement loops, hosted inside Home Assistant.

    python3 server.py --options /data/options.json --data /data --port 8095

Once a day at `run_at` (a wall time in Home Assistant's zone) the check suite runs (a run more than ten minutes after its slot is skipped and
recorded, and a run is never started while another is running) against the Supervisor and
core APIs with the add-on's own token, the last day of the logbook is mined for
overrides, the HVAC energy per degree-day is brought up to date (loop 7), the
manual-action record is scored (loop 4), the UniFi network is checked, findings and the corpus are written under
/data, and a summary goes to the notify target. A websocket subscription records
manual actions as they happen. The ingress page charts the latest findings, the
run history, the override ranking, the HVAC weeks and days and the action record
from /api/latest.json, /api/history.json, /api/overrides.json,
/api/controller.json and /api/actions.json, which serve other tools too;
/api/network.json holds the network checks' current state. Everything but /healthz
answers only the Supervisor (ingress), Core and the add-ons named in `api_peers`.
Standard library only.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import logging
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backups
import checks
import collector as col
import controller as ctl
import hass_ws
import network as nw
import overrides as ov
import page
from zoneinfo import ZoneInfo

VERSION = "0.15.1"
LOG = logging.getLogger("loops")
# A run more than this after its slot is skipped, not replayed: a restart or a paused VM must not
# run the nightly checks in the middle of the day.
SLOT_GRACE = dt.timedelta(minutes=10)
# Home Assistant's zone is read again this often, so a zone changed in Home Assistant reaches the slot and the days.
ZONE_REFRESH = dt.timedelta(minutes=10)
# Lines about store files set aside, kept on disk until a state write carries them.
STORE_NOTICES = "store_notices.jsonl"
# The backup sweep's removals, one line each, written before each is asked for.
SWEEP_JOURNAL = "backup_sweep.jsonl"
# The scheduler looks at the clock this often, far inside SLOT_GRACE, so no slot waits on a long sleep.
TICK_SECONDS = 30
# How many slot outcomes the ledger keeps, and how many missed nights and unfinished runs the page lists.
SLOTS_KEPT = 60
# A manual-action collector not connected this long is a warning in the nightly run; a Core restart is shorter.
COLLECTOR_DOWN_WARN = dt.timedelta(minutes=10)
MISSED_KEPT = 30
# The Supervisor (the ingress gateway) and Core on the Supervisor network.
FIXED_PEERS = ("172.30.32.1", "172.30.32.2")


def peer_allowed(addr: str, fixed: tuple[str, ...], names, resolve=socket.gethostbyname_ex) -> bool:
    """An add-on's address changes when it restarts, so its name is resolved at each request."""
    if addr in fixed:
        return True
    for name in names:
        try:
            _host, _aliases, addresses = resolve(name)
        except OSError:
            continue
        if addr in addresses:
            return True
    return False


def load_options(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    return doc if isinstance(doc, dict) else {}


def _aware(value) -> dt.datetime:
    when = dt.datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError(f"{value} has no offset")
    return when


def state_shape(doc) -> None:
    """Raise unless the scheduler's fields have the types its readers use: the last run, the ledger and its entries,
    the running mark and the page's lines. The checks' own keys are theirs, each read under its own guard."""
    if not isinstance(doc, dict):
        raise TypeError("not an object")
    if doc.get("last_run") is not None:
        _aware(doc["last_run"])
    if not isinstance(doc.get("last_run_unknown", False), bool):
        raise TypeError("last_run_unknown is not a flag")
    slots = doc.get("slots")
    if slots is not None:
        if not isinstance(slots, dict):
            raise TypeError("the ledger is not an object")
        for day, entry in slots.items():
            dt.date.fromisoformat(day)
            if not isinstance(entry, dict) or not isinstance(entry.get("outcome"), str):
                raise TypeError(f"the ledger entry {day} is not an outcome")
            _aware(entry["at"])
            for key in ("written", "slot"):
                if entry.get(key) is not None:
                    _aware(entry[key])
    running = doc.get("running")
    if running is not None and not (isinstance(running, dict) and isinstance(running.get("started"), str)):
        raise TypeError("running mark without its start")
    missed = doc.get("missed", [])
    if not isinstance(missed, list) or not all(isinstance(m, dict) for m in missed):
        raise TypeError("missed is not a list of lines")


def history_shape(doc) -> None:
    if not isinstance(doc, list) or not all(isinstance(r, dict) and isinstance(r["ran_at"], str) for r in doc):
        raise TypeError("not a list of runs")


def latest_shape(doc) -> None:
    if not isinstance(doc, dict) or not isinstance(doc["ran_at"], str):
        raise TypeError("not a run record")


def sync_dir(path: str) -> None:
    """Make a rename in `path` durable. A directory cannot be opened for this on every platform; there it is skipped."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_durably(path: str, text: str) -> None:
    """Replace `path` atomically and durably: the new contents reach the disk before the rename, and the rename before
    this returns, so a power cut leaves the old file or the new one, never an empty or torn one."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    sync_dir(os.path.dirname(path))


def append_line(path: str, doc: dict) -> None:
    """Append one JSON line and make it durable. A last line an earlier write left torn (a full disk, a power cut) is
    closed first, so it cannot run into this one."""
    line = json.dumps(doc, separators=(",", ":")).encode() + b"\n"
    with open(path, "a+b") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                line = b"\n" + line
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def read_lines(path: str) -> list[dict]:
    """The JSON objects of a line file; a line that cannot be read is passed over."""
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                out.append(entry)
    return out


class Store:
    """The run record and the state, written atomically and durably. A file that cannot be read in the shape its
    reader needs is set aside under a name of its own and read as absent, with a line on the page kept on disk until a
    state write carries it. A state that is unreadable or lost after the add-on has run is rebuilt from the run record:
    only a store that never existed is a new install, so a lost store never makes a run due outside a slot."""

    def __init__(self, data_dir: str, now=None):
        self.dir = data_dir
        self.now = now or (lambda: dt.datetime.now(dt.UTC))
        os.makedirs(os.path.join(data_dir, "findings"), exist_ok=True)
        # reentrant: rebuilding the state reads the run record, and a read can set a file aside and add a notice
        self._mend = threading.RLock()

    def _path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def notice(self, detail: str) -> None:
        """A line for the page about the store, on disk until a state write carries it."""
        LOG.warning(detail)
        stamp = self.now().astimezone(dt.UTC).isoformat(timespec="seconds")
        with self._mend:
            append_line(self._path(STORE_NOTICES), {"kind": "unreadable", "at": stamp, "recorded": stamp, "detail": detail})

    def notices(self) -> list[dict]:
        """The lines not yet carried by a state write."""
        return read_lines(self._path(STORE_NOTICES))

    def _read(self, name: str, default, shape):
        path = self._path(name)
        with self._mend:
            if not os.path.exists(path):
                return default
            try:
                with open(path, encoding="utf-8") as fh:
                    doc = json.load(fh)
                shape(doc)
                return doc
            except (ValueError, TypeError, KeyError, AttributeError) as err:
                why = f"{type(err).__name__}: {err}"[:200]
            aside = f"{name}.unreadable-{self.now().astimezone(dt.UTC):%Y%m%dT%H%M%SZ}"
            os.replace(path, self._path(aside))
            sync_dir(self.dir)
            self.notice(f"{name} could not be read ({why}); it is kept as {aside} and read as empty")
            return default

    def _write(self, name: str, doc) -> None:
        write_durably(self._path(name), json.dumps(doc))

    def ran_before(self) -> bool:
        """Whether the add-on has run here: a run record, a run's findings or a store file set aside."""
        names = os.listdir(self.dir)
        return any(n in ("latest.json", "history.json") or ".unreadable-" in n for n in names) or bool(os.listdir(self._path("findings")))

    def last_run(self) -> str | None:
        """The last run the run record holds: latest.json, else the newest row of history.json."""
        latest = self.latest()
        history = [] if latest else self.history()
        for at in [latest["ran_at"]] if latest else [r["ran_at"] for r in history[-1:]]:
            try:
                _aware(at)
            except (TypeError, ValueError):
                return None
            return at
        return None

    def state(self) -> dict:
        with self._mend:
            existed = os.path.exists(self._path("state.json"))
            doc = self._read("state.json", None, state_shape)
            if doc is not None:
                return doc
            if not self.ran_before():
                return {}  # a new install: its first run runs at start
            if not existed:
                self.notice("state.json was missing though the add-on has run here; the schedule starts again from the last run it can read")
            last = self.last_run()
            # with no readable time the latest slot is taken as settled: the next slot runs, nothing before it
            return self.save_state({"last_run": last} if last else {"last_run_unknown": True})

    def save_state(self, state: dict) -> dict:
        """Write the state with the notices not yet carried; return what was written."""
        with self._mend:
            have = state.get("missed", [])
            pending = [n for n in self.notices() if n not in have]
            if pending:
                state = {**state, "missed": [*have, *pending][-MISSED_KEPT:]}
            self._write("state.json", state)
            if os.path.exists(self._path(STORE_NOTICES)):
                os.remove(self._path(STORE_NOTICES))
                sync_dir(self.dir)
            return state

    def latest(self) -> dict | None:
        return self._read("latest.json", None, latest_shape)

    def history(self) -> list[dict]:
        return self._read("history.json", [], history_shape)

    def save_run(self, run: dict) -> None:
        self._write(os.path.join("findings", f"{run['ran_at'][:10]}.json"), run)
        self._write("latest.json", run)
        self.add_history(run)

    def add_history(self, run: dict) -> None:
        """The run's history row, once: a recovery repeating the write finds the row there."""
        history = self.history()
        if history and history[-1]["ran_at"] == run["ran_at"]:
            return
        history.append({"ran_at": run["ran_at"], "counts": run["counts"], "overrides": run["overrides"], "seconds": run["seconds"]})
        self._write("history.json", history[-365:])


class Loops:
    def __init__(self, options: dict, data_dir: str, api: checks.Api | None = None, now=None):
        self.options = options
        self.now = now or (lambda: dt.datetime.now(dt.UTC))
        self.store = Store(data_dir, self.now)
        self.corpus = ov.Corpus(data_dir)
        self.api = api or checks.Api(os.environ.get("SUPERVISOR_TOKEN", ""))
        self.lock = threading.Lock()
        self.controller = ctl.Controller(data_dir)
        self.data_dir = data_dir
        self._tz: ZoneInfo | None = None
        self._tz_read = dt.datetime.min.replace(tzinfo=dt.UTC)
        self._zone_error: str | None = None
        self._collector: col.Collector | None = None
        self._first_tried = False
        self.socket = lambda: hass_ws.CoreSocket(os.environ.get("SUPERVISOR_TOKEN", ""))

    def tz(self) -> ZoneInfo:
        """Home Assistant's own time zone, read from Core; local days and the nightly slot are its days. The process's
        own zone is never read: the add-on's process does not get the container's TZ. Raises until Core has answered
        once; `zone_known` keeps it current."""
        if self._tz is None:
            self._set_zone(ZoneInfo(self.api.core("/config")["time_zone"]))
        return self._tz

    def _set_zone(self, zone: ZoneInfo) -> None:
        if self._tz is not None and zone != self._tz:
            LOG.info("Home Assistant's time zone changed from %s to %s", self._tz, zone)
        self._tz, self._tz_read = zone, self.now()
        if self._collector is not None:
            self._collector.tz = zone

    def zone_known(self) -> bool:
        """Whether Home Assistant's zone is known, read again every ZONE_REFRESH: the zone can be changed in Home
        Assistant while the add-on runs. A failed read keeps the zone last read, so Core restarting at the slot costs
        no night. A failed read is logged once while its error stays the same."""
        if self._tz is not None and abs(self.now() - self._tz_read) < ZONE_REFRESH:
            return True
        try:
            self._set_zone(ZoneInfo(self.api.core("/config")["time_zone"]))
        except Exception as err:
            error = f"{type(err).__name__}: {err}"
            if error != self._zone_error:
                if self._tz is None:
                    LOG.warning("the nightly slot waits for Home Assistant's time zone: %s", error)
                else:
                    LOG.warning("Home Assistant's time zone could not be read again, %s stands: %s", self._tz, error)
                self._zone_error = error
            return self._tz is not None
        self._zone_error = None
        return True

    @property
    def collector(self) -> col.Collector:
        if self._collector is None:
            self._collector = col.Collector(self.data_dir, self.tz())
        return self._collector

    def run_collector(self, stop: threading.Event) -> None:
        backoff, last_error = 10, None
        while not stop.is_set():
            try:
                collector = self.collector
                if last_error is not None:
                    LOG.info("collector setup recovered")
                    last_error = None
                backoff = 10
                collector.run(stop, self.socket, self.now)
                if stop.is_set():
                    break
                raise RuntimeError("collector exited")
            except Exception as err:
                error = f"{type(err).__name__}: {err}"
                if self._collector is not None:
                    self._collector.failed(error, self.now())
                if error != last_error:
                    LOG.warning("collector setup failed: %s", error)
                    last_error = error
            if stop.wait(backoff):
                break
            backoff = min(backoff * 2, 300)

    def loop7(self, now: dt.datetime) -> list[dict]:
        if not self.options.get("hvac_zones"):
            return []
        try:
            today = now.astimezone(self.tz()).date()
            with self.socket() as ws:
                s = self.controller.update(ws, self.options, self.tz(), today)
        except ctl.ConfigError as err:
            return [checks.finding("hvac_per_degree_day", "info", f"loop 7 not measuring: {err}")]
        except Exception as err:
            return [checks.finding("hvac_per_degree_day", "warn", f"HVAC statistics read failed: {type(err).__name__}: {err}")]
        out = []
        day = s["latest_day"]
        if day and (day["temperature"]["missing"] or not all(z["complete"] for z in day["zones"].values())):
            gaps = [f"temperature {day['temperature']['missing']}h"] if day["temperature"]["missing"] else []
            gaps += [f"{n} {sum(c['missing'] for c in z['circuits'].values())}h" for n, z in day["zones"].items() if not z["complete"]]
            out.append(checks.finding("hvac_per_degree_day", "warn", f"HVAC inputs missing on {day['date']}: {', '.join(gaps)}", value=day))
        # the newest week always, unavailable reasons included, and the newest measured one when older
        weeks = [s["latest_week"]] if s["latest_week"] else []
        if s["latest_measured_week"] and (not weeks or s["latest_measured_week"]["week"] != weeks[0]["week"]):
            weeks.append(s["latest_measured_week"])
        for week in weeks:
            parts = [f"{n} {z['kwh_per_cdd']} ({z['days_counted']}d)" if z["kwh_per_cdd"] is not None else f"{n} unavailable ({z['reason']})" for n, z in week["zones"].items()]
            out.append(checks.finding("hvac_per_degree_day", "info", f"kWh per CDD65, {week['week']} (arm {', '.join(week['arms'])}): {'; '.join(parts)}", value=week))
        return out

    def loop4(self, now: dt.datetime) -> list[dict]:
        try:
            today = now.astimezone(self.tz()).date()
            self.collector.compress(today.isoformat())
            s = self.collector.score(today)
        except Exception as err:
            return [checks.finding("manual_actions", "warn", f"action record unreadable: {type(err).__name__}: {err}")]
        out = []
        c = self.collector
        if c.error and not c.connected_since and c.failing_since and now - dt.datetime.fromisoformat(c.failing_since) >= COLLECTOR_DOWN_WARN:
            # the collector's own state: the current cause, since it last lost its connection
            out.append(checks.finding("manual_actions", "warn", f"manual-action collector not recording since {c.failing_since}: {c.error}"))
        title = f"manual actions: {s['complete_days']} complete days of {s['needed_days']}, {s['supported']} actions"
        if "hour_bucket" in s:
            hb = s["hour_bucket"]
            title += f"; hour buckets reproduce {hb['reproduced']} of {hb['of']} held out with {hb['false_positives']} false positives"
        if s["provisional"]:
            title += " (provisional)"
        return [*out, checks.finding("manual_actions", "info", title, value=s)]

    def network(self, previous: dict | None) -> tuple[list[dict], dict | None]:
        def cameras() -> dict[str, str]:
            with self.socket() as ws:
                return nw.protect_macs(ws)

        try:
            return nw.check(self.options, previous, cameras, lambda: checks.host_gateway(self.api))
        except Exception as err:
            return [checks.finding("network", "warn", f"check network failed: {type(err).__name__}: {err}")], None

    def backup_sweep(self, now: dt.datetime) -> list[dict]:
        days = int(self.options.get("backup_sweep_days") or 0)
        if not days:
            return []
        run = now.isoformat(timespec="seconds")
        try:
            with self.socket() as ws:
                return backups.sweep(ws, self.backup_slugs, days, now, lambda row: self.journal_removal(run, row))
        except Exception as err:
            return [checks.finding("backup_sweep", "warn", f"Backup sweep failed: {type(err).__name__}: {err}")]

    def journal_removal(self, run: str, row: dict) -> None:
        """A line per removal, written before Core is asked: the run's own record is written only when the run ends,
        so a run stopped partway names what it removed from here."""
        append_line(os.path.join(self.data_dir, SWEEP_JOURNAL), {"run": run, "backup_id": row["backup_id"], "name": row["name"], "date": row["date"]})

    def removals_asked(self, run: str) -> list[dict]:
        """The removals the run that started at `run` asked for; a line that cannot be read is passed over."""
        return [e for e in read_lines(os.path.join(self.data_dir, SWEEP_JOURNAL)) if e.get("run") == run]

    def backup_slugs(self) -> list[str]:
        """The slugs the Supervisor lists; a reply without the list raises rather than reading as empty."""
        return [b["slug"] for b in self.api.get("/backups/info")["backups"]]

    def backup_plan(self, days: int | None = None) -> dict:
        """The sweep's dry run: what it would remove now, removing nothing."""
        configured = int(self.options.get("backup_sweep_days") or 0)
        days = days or configured or backups.DEFAULT_DAYS
        with self.socket() as ws:
            p = backups.plan(ws.call("backup/info"), days, self.now())
        return {"enabled": bool(configured), **p}

    @contextlib.contextmanager
    def exclusive(self):
        """The one owner of "a run is running": a second claimant is dropped, never queued. The holder leaves
        state describing its run: a failure is recorded before the lock is released, and a mark left by a
        process that died is settled by the next holder, since a live run would still hold the lock."""
        if not self.lock.acquire(blocking=False):
            LOG.info("start dropped: a run is already running")
            yield False
            return
        try:
            self.recover_running("interrupted", "did not finish; it is marked failed and not resumed")
            yield True
        except Exception as err:
            self.recover_running("failed", f"raised {type(err).__name__}; it is marked failed and not resumed")
            raise
        finally:
            self.lock.release()

    def ledgered(self, state: dict, now: dt.datetime) -> dict:
        """The state with its slot ledger, as `now` can trust it. An entry carries the clock reading it was
        written under (`written`); one written after `now` came from a clock that was ahead, so it stands for
        no slot and is dropped. A state from before the ledger (0.14) has every slot up to its `last_run`
        settled as ran, recorded nowhere, so an upgrade neither repeats a run nor reports a skip; one rebuilt with
        its last run unreadable has the latest slot settled as unknown, so the next slot runs and nothing before it.
        An entry is keyed by its local date and records where its slot was placed; `replaced` judges an entry whose
        slot a zone or `run_at` change moved."""
        slots = state.get("slots")
        if slots is None:
            slots = {}
            if state.get("last_run"):
                last = dt.datetime.fromisoformat(state["last_run"])
                slots[self.latest_slot(last).date().isoformat()] = {"outcome": "ran", "at": state["last_run"], "written": state["last_run"]}
            elif state.get("last_run_unknown"):
                # the add-on ran before and when is lost: the latest slot counts as settled, so the next one runs
                stamp = now.isoformat(timespec="seconds")
                slots[self.latest_slot(now).date().isoformat()] = {"outcome": "unknown", "at": stamp, "written": stamp}
        trusted = {i: e for i, e in slots.items() if _aware(e.get("written") or e["at"]) <= now}
        newest = max((_aware(e.get("written") or e["at"]) for e in trusted.values()), default=None)
        kept = {i: e for i, e in ((i, self.replaced(i, e, newest)) for i, e in trusted.items()) if e is not None}
        return {**state, "slots": kept}

    def placed(self, day: str) -> str:
        """Where the slot of `day` falls now, as a UTC instant: each outcome records it, so a zone or `run_at` change shows."""
        return self.slot_at(dt.date.fromisoformat(day)).astimezone(dt.UTC).isoformat(timespec="seconds")

    def replaced(self, day: str, entry: dict, newest: dt.datetime | None) -> dict | None:
        """The outcome for `day` after a zone or `run_at` change may have moved its slot. It stands where the slot was not
        moved, or where the scheduler judged the ledger at or after the slot's new time (`newest`, the latest outcome
        written), and then takes the new place so it is judged once. Otherwise it was written for an instant the night
        no longer has and is dropped: the night runs at its new time, or is recorded as skipped when that has passed.
        An outcome from before 0.15.1 records no place and stands."""
        if entry.get("slot") is None or self._tz is None:
            return entry
        place = self.placed(day)
        if entry["slot"] == place:
            return entry
        if newest is not None and newest >= _aware(place) - SLOT_GRACE:
            return {**entry, "slot": place}
        return None

    def settle(self, state: dict, slot_id: str, outcome: str, at: str) -> None:
        """Write a slot's outcome, once: ran, late, failed or interrupted, and never changed while it stands.
        The caller saves the state."""
        slots = state["slots"]
        if slot_id not in slots:
            slots[slot_id] = {"outcome": outcome, "at": at, "written": self.now().isoformat(timespec="seconds"), "slot": self.placed(slot_id)}
            for old in sorted(slots)[:-SLOTS_KEPT]:
                del slots[old]

    def note(self, state: dict, kind: str, at: str, detail: str, **extra) -> None:
        """A line for the page: a night that did not run, a run that did not finish, a summary that was not sent."""
        entry = {"kind": kind, "at": at, "recorded": self.now().isoformat(timespec="seconds"), "detail": detail, **extra}
        state["missed"] = [*state.get("missed", []), entry][-MISSED_KEPT:]

    def recover_running(self, kind: str, why: str) -> None:
        """A run marked running that is not running ended without its state write. If its record was saved
        only the commit was lost, and it is finished; else the run failed, and a failed nightly is not resumed."""
        state = self.ledgered(self.store.state(), self.now())
        run = state.pop("running", None)
        if run is None:
            return
        saved = self.store.latest()
        if saved and saved.get("ran_at") == run["started"]:
            LOG.info("the run that started %s was saved; its state write is finished", run["started"])
            self.store.add_history(saved)
            state["last_run"] = run["started"]
            if run.get("slot"):
                self.settle(state, run["slot"], "ran", run["started"])
            if (self.options.get("notify_target") or "").strip():
                self.note(state, "summary_lost", run["started"], f"the run that started {run['started']} was saved, but its summary was not sent")
        else:
            detail = f"the run that started {run['started']} {why}"
            asked = self.removals_asked(run["started"])
            if asked:
                detail += "; its backup sweep had asked to remove " + ", ".join(f"{e.get('name')} ({e.get('backup_id')})" for e in asked) + ", which may be gone"
            LOG.warning(detail)
            if run.get("slot"):
                self.settle(state, run["slot"], kind, run["started"])
            self.note(state, kind, run["started"], detail)
        self.store.save_state(state)

    def run_once(self) -> dict | None:
        """A manual run now, or None when a run is already running. It is not a nightly and settles no slot."""
        with self.exclusive() as held:
            return self._run() if held else None

    def _run(self, slot_id: str | None = None) -> dict:
        started = time.monotonic()
        now = self.now()
        state = self.ledgered(self.store.state(), now)
        # The mark stays until the run is saved, so a start that finds it knows the run never finished. The run
        # carries what was written, so a line about a file set aside since the last write is not lost at the commit.
        marked = self.store.save_state({**state, "running": {"started": now.isoformat(timespec="seconds"), "slot": slot_id}})
        state = {k: v for k, v in marked.items() if k != "running"}
        findings, new_state = checks.run_all(self.api, self.options, state, now)
        found: list[dict] = []
        fires = {}
        try:
            rows = ov.fetch_logbook(self.api, now - dt.timedelta(days=1), now)
            found = ov.find_overrides(rows, int(self.options.get("override_window_s") or 300))
            fires = ov.automation_fires(rows)
            self.corpus.append(found)
            self.corpus.add_fires(now.date().isoformat(), fires)
        except Exception as err:
            findings.append(checks.finding("overrides", "warn", f"logbook read failed: {type(err).__name__}: {err}"))
        findings += self.loop7(now)
        findings += self.loop4(now)
        out, net = self.network(state.get("network"))
        findings += out
        if net is not None:
            new_state["network"] = net
        findings += self.backup_sweep(now)
        optional = {**new_state.pop("optional", {}), **self.optional()}
        counts = {s: sum(1 for f in findings if f["severity"] == s) for s in ("action", "warn", "info")}
        run = {
            "ran_at": now.isoformat(timespec="seconds"),
            "findings": findings,
            "counts": counts,
            "overrides": len(found),
            "runs_undone": ov.runs_undone(found),
            "automations_fired": sum(fires.values()) if fires else 0,
            "seconds": round(time.monotonic() - started, 1),
            "optional": optional,
        }
        new_state["last_run"] = run["ran_at"]
        new_state.pop("last_run_unknown", None)
        if slot_id:
            self.settle(new_state, slot_id, "ran", run["ran_at"])
        # The record first; the state write settles the slot and clears the mark, so it is the one commit point.
        self.store.save_run(run)
        self.store.save_state(new_state)
        self.send_summary(run)
        LOG.info("run: %s findings %s, %d overrides, %.1fs", counts, "", len(found), run["seconds"])
        return run

    def optional(self) -> dict[str, str]:
        """The checks that need a service of their own: on once its option is set, silent when off."""
        return {
            "unifi_network": nw.status(self.options),
            "hvac_per_degree_day": "on" if self.options.get("hvac_zones") else "off",
            "backup_sweep": "on" if self.options.get("backup_sweep_days") else "off",
        }

    def send_summary(self, run: dict) -> None:
        """Send the phone summary; one that was not sent is a line on the page, not only in the log."""
        try:
            lost = self.notify(run)
        except Exception as err:
            lost = type(err).__name__
        if lost:
            state = self.store.state()
            self.note(state, "summary_lost", run["ran_at"], f"the summary of the run that started {run['ran_at']} was not sent: {lost}")
            self.store.save_state(state)

    def notify(self, run: dict) -> str | None:
        """The summary to the notify target; the reason it was not sent, or None."""
        target = (self.options.get("notify_target") or "").strip()
        if not target:
            return None
        c = run["counts"]
        top = sorted(run["findings"], key=lambda f: {"action": 0, "warn": 1, "info": 2}.get(f["severity"], 3))
        lines = [f"{c['action']} action, {c['warn']} warn, {c['info']} info; {run['overrides']} overrides yesterday"]
        lines += [f"- {f['title']}" for f in top[:4]]
        # The memory review, the options collector and the backup sweep have their own lines, so a busy night does not push them out of the top four.
        lines += [f"- {f['title']}" for f in top[4:] if f["check"] in ("memory_review", "options_collector", "backup_sweep") or f["check"].startswith("network")]
        code = self.api.post_core(f"/services/notify/{target}", {"title": "Loops: nightly checks", "message": "\n".join(lines)})
        if code >= 300:
            LOG.warning("notify %s answered %s", target, code)
            return f"{target} answered HTTP {code}"
        return None

    def slot_at(self, day: dt.date) -> dt.datetime:
        """The instant `run_at` falls on `day` in Home Assistant's zone, as a wall time in that zone. On a clock change
        the offset in force before the change places it (fold 0): a wall time the change skips runs at the instant it
        would have had, an hour later on the wall clock, and a wall time the change repeats runs at its first occurrence."""
        hh, mm = (self.options.get("run_at") or "03:30").split(":")
        tz = self.tz()
        return dt.datetime.combine(day, dt.time(int(hh), int(mm)), tzinfo=tz).astimezone(dt.UTC).astimezone(tz)

    def latest_slot(self, now: dt.datetime) -> dt.datetime:
        day = now.astimezone(self.tz()).date()
        slot = self.slot_at(day)
        return slot if slot <= now else self.slot_at(day - dt.timedelta(days=1))

    def next_slot(self, now: dt.datetime) -> dt.datetime:
        day = now.astimezone(self.tz()).date()
        slot = self.slot_at(day)
        return slot if slot > now else self.slot_at(day + dt.timedelta(days=1))

    def unsettled(self, now: dt.datetime, state: dict) -> list[tuple[dt.date, dt.date]]:
        """The runs of consecutive slots, up to the latest, that have no outcome, oldest first. They lie between
        the ledger's entries and after its newest, so a pause of any length is counted, not only the part the
        ledger can hold; with no entry only the latest slot is judged. An entry ahead of the latest slot
        matches no slot yet. A slot's id is its local date."""
        latest = self.latest_slot(now).date()
        held = sorted(d for d in map(dt.date.fromisoformat, state["slots"]) if d <= latest)
        if not held:
            return [(latest, latest)]
        one = dt.timedelta(days=1)
        return [(a + one, b - one) for a, b in zip(held, [*held[1:], latest + one], strict=True) if b - a > one]

    def skip(self, state: dict, first: dt.date, last: dt.date, now: dt.datetime) -> None:
        """Record consecutive skipped slots: each in the ledger (the newest SLOTS_KEPT can be held), the run
        of them as one line, so a long pause is one line and pushes no other record out."""
        count = (last - first).days + 1
        first_slot, last_slot = self.slot_at(first), self.slot_at(last)
        for n in range(min(count, SLOTS_KEPT)):
            day = last - dt.timedelta(days=n)
            self.settle(state, day.isoformat(), "late", self.slot_at(day).isoformat(timespec="seconds"))
        over = f"over the {SLOT_GRACE.seconds // 60} minute limit; next run {self.next_slot(now):%Y-%m-%d %H:%M}"
        if count == 1:
            detail = f"the {first_slot:%Y-%m-%d %H:%M} run was skipped: this check came {int((now - first_slot).total_seconds() // 60)} minutes after it, {over}"
        else:
            detail = f"{count} nightly runs were skipped, {first_slot:%Y-%m-%d} to {last_slot:%Y-%m-%d}: this check came after each one's time, {over}"
        LOG.warning(detail)
        self.note(state, "late", first_slot.isoformat(timespec="seconds"), detail, to=last_slot.isoformat(timespec="seconds"), count=count)

    def tick(self) -> None:
        """Judge every slot that has come, once; the scheduler calls it every TICK_SECONDS. The latest runs within
        SLOT_GRACE of its time, and every other slot without an outcome is recorded as skipped, so each slot ends
        once whatever the clock or the process did. A busy lock, or Core not answering with Home Assistant's zone,
        leaves all of it for a later tick: nothing is run, settled or written until a slot can be placed."""
        now = self.now()
        if not self.zone_known():
            return
        raw = self.store.state()
        state = self.ledgered(raw, now)
        if not (self.first_run_due(state) or self.unsettled(now, state) or state["slots"] != raw.get("slots")):
            return
        with self.exclusive() as held:
            if not held:
                return
            raw = self.store.state()
            state = self.ledgered(raw, now)
            first = self.first_run_due(state)
            ranges = self.unsettled(now, state)
            slot = self.latest_slot(now)
            latest = slot.date()
            run_latest = first or (bool(ranges) and ranges[-1][1] == latest and now - slot <= SLOT_GRACE)
            if run_latest and ranges and ranges[-1][1] == latest:
                begin, _ = ranges.pop()
                if begin < latest:
                    ranges.append((begin, latest - dt.timedelta(days=1)))
            for begin, end in ranges:
                self.skip(state, begin, end, now)
            if ranges or state["slots"] != raw.get("slots"):
                self.store.save_state(state)
            if run_latest:
                self._first_tried = self._first_tried or first
                self._run(latest.isoformat())

    def first_run_due(self, state: dict) -> bool:
        """No run ever completed, and none was attempted since this process started."""
        return not state.get("last_run") and not state.get("last_run_unknown") and not self._first_tried

    def schedule(self) -> dict:
        """When the nightly run is due and what did not run: skipped nights and runs that did not finish."""
        state = self.store.state()
        missed = state.get("missed", [])
        return {
            "run_at": self.options.get("run_at") or "03:30",
            # no zone, no slot: the page still gets what did not run
            "next": self.next_slot(self.now()).isoformat(timespec="seconds") if self.zone_known() else None,
            "running": self.lock.locked(),
            "last_run": state.get("last_run"),
            # a notice about a store file set aside shows before a state write carries it
            "missed": [*missed, *(n for n in self.store.notices() if n not in missed)],
        }

    def scheduler(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception("scheduled run failed")
            if stop.wait(TICK_SECONDS):
                break


def make_handler(loops: Loops, fixed_peers: tuple[str, ...] = FIXED_PEERS):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"loops/{VERSION}"

        def log_message(self, fmt, *args):
            LOG.debug(fmt, *args)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _refused(self) -> bool:
            names = [n for n in loops.options.get("api_peers") or [] if n]
            if peer_allowed(self.client_address[0], fixed_peers, names):
                return False
            self._send(403, b"forbidden\n", "text/plain; charset=utf-8")
            return True

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/healthz":
                self._send(200, b"ok\n", "text/plain; charset=utf-8")
            elif self._refused():
                return
            elif path == "/api/latest.json":
                self._send(200, json.dumps(loops.store.latest()).encode(), "application/json")
            elif path == "/api/overrides.json":
                self._send(200, json.dumps(loops.corpus.ranking(now=loops.now())).encode(), "application/json")
            elif path == "/api/snapshot.json":
                try:
                    doc = checks.snapshot(loops.api)
                except Exception as err:
                    # A snapshot that could not be read must not look like an empty one.
                    self._send(502, json.dumps({"error": type(err).__name__}).encode(), "application/json")
                    return
                self._send(200, json.dumps(doc).encode(), "application/json")
            elif path == "/api/controller.json":
                self._send(200, json.dumps({"days": loops.controller.days()[-60:], "weeks": loops.controller.weeks()}).encode(), "application/json")
            elif path == "/api/actions.json":
                c = loops.collector
                score = next((f["value"] for f in (loops.store.latest() or {}).get("findings", []) if f["check"] == "manual_actions"), None)
                today = loops.now().astimezone(loops.tz()).date().isoformat()
                doc = {"connected_since": c.connected_since, "error": c.error, "failing_since": c.failing_since, "today": c.today(today), "gaps": c.gaps()[-50:], "score": score}
                self._send(200, json.dumps(doc).encode(), "application/json")
            elif path == "/api/network.json":
                self._send(200, json.dumps(loops.store.state().get("network")).encode(), "application/json")
            elif path == "/api/backup_sweep.json":
                query = parse_qs(urlsplit(self.path).query)
                try:
                    days = int(query["days"][0]) if "days" in query else None
                    if days is not None and not 1 <= days <= 90:
                        raise ValueError(days)
                except ValueError:
                    self._send(400, b"days is 1 to 90\n", "text/plain; charset=utf-8")
                    return
                try:
                    doc = loops.backup_plan(days)
                except Exception as err:
                    # A plan that could not be read must not look like an empty one.
                    self._send(502, json.dumps({"error": type(err).__name__}).encode(), "application/json")
                    return
                self._send(200, json.dumps(doc).encode(), "application/json")
            elif path == "/api/schedule.json":
                self._send(200, json.dumps(loops.schedule()).encode(), "application/json")
            elif path == "/api/history.json":
                self._send(200, json.dumps(loops.store.history()).encode(), "application/json")
            elif path in ("/", "/index.html"):
                self._send(200, page.PANEL, "text/html; charset=utf-8")
            else:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")

        def do_POST(self):
            path = urlsplit(self.path).path
            if self._refused():
                return
            if path == "/api/run":
                run = loops.run_once()
                if run is None:
                    self._send(409, json.dumps({"error": "a run is already running"}).encode(), "application/json")
                    return
                self._send(200, json.dumps({"ran_at": run["ran_at"], "counts": run["counts"], "overrides": run["overrides"]}).encode(), "application/json")
            else:
                self._send(404, b"not found\n", "text/plain; charset=utf-8")

    return Handler


def serve(loops: Loops, port: int, host: str = "0.0.0.0", fixed_peers: tuple[str, ...] = FIXED_PEERS) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(loops, fixed_peers))
    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--options", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--port", type=int, default=8095)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    loops = Loops(load_options(args.options), args.data)
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    try:
        ping = loops.api.get("/supervisor/ping")
    except Exception as err:  # the first thing to know when every check reads 401
        ping = f"{type(err).__name__}: {err}"
    LOG.info("supervisor token present: %s (%d chars); ping: %s", bool(token), len(token), ping)
    server = serve(loops, args.port)
    stop = threading.Event()
    threading.Thread(target=loops.scheduler, args=(stop,), name="scheduler", daemon=True).start()
    threading.Thread(target=loops.run_collector, args=(stop,), name="collector", daemon=True).start()
    LOG.info("serving on :%d, version %s, nightly run at %s", args.port, VERSION, loops.options.get("run_at") or "03:30")
    on = {
        "Uptime Kuma": "on" if loops.options.get("kuma_api_key") else "off (set kuma_api_key)",
        "agent memory": "on" if checks.memory_url(loops.options) else "off (set memory_url)",
        "options collector": "on" if checks.collector_url(loops.options) else "off (set collector_url)",
        "UniFi network": "on" if nw.status(loops.options) == "on" else "off (set unifi_username and unifi_password)",
        "HVAC per degree-day": "on" if loops.options.get("hvac_zones") else "off (set hvac_zones)",
        "backup sweep": f"on, {loops.options['backup_sweep_days']} days" if loops.options.get("backup_sweep_days") else "off (set backup_sweep_days)",
    }
    LOG.info("optional checks: %s", "; ".join(f"{k} {v}" for k, v in on.items()))
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop.set()
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
