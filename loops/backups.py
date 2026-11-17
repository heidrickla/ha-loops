"""The backup sweep. A backup Home Assistant's automatic schedule did not make (a hand-named
pre-change backup, an update's backup) is a short-lived rollback point: nothing else ever removes
it. Each night those older than `backup_sweep_days` are removed one at a time, each by its own id
through Core's `backup/delete`.

Two properties hold on every path. The plan comes from a complete, readable list: while any backup
location failed to answer, nothing is planned, and a row that cannot be read is kept. A removal is
reported only on evidence: the backup was in the Supervisor's list before, its delete succeeded
with no location error, and a later read of that list no longer holds it; every other outcome is
named in a warning.

Kept whatever their age: automatic backups (Home Assistant's retention owns them), backups with a
copy off the VM, and names starting `keep-`. Nothing is removed unless an automatic backup from the
last two days reached a location off the VM, so the rollback points are never the only copies.
"""

from __future__ import annotations

import datetime as dt

from checks import finding

LOCAL = "hassio.local"
KEEP_PREFIX = "keep-"
FRESH_AUTOMATIC_DAYS = 2
# The dry run's days when `backup_sweep_days` is unset (Lewis, 2026-11-08: three days).
DEFAULT_DAYS = 3
TITLE_NAMES = 5


def _date(backup: dict) -> dt.datetime:
    """The backup's time, which must carry its offset; anything else raises ValueError."""
    when = dt.datetime.fromisoformat(str(backup["date"]).replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("date without an offset")
    return when


def _agents(backup: dict) -> dict:
    agents = backup.get("agents")
    if not isinstance(agents, dict) or not all(isinstance(a, dict) for a in agents.values()):
        raise ValueError("agents unreadable")
    return agents


def _read(backup: dict, now: dt.datetime) -> tuple[dict, dt.timedelta]:
    """The row the plan shows and the backup's exact age, which the rules decide on (the row's `age_days` is rounded
    for reading), or ValueError naming what is unreadable."""
    if not isinstance(backup.get("backup_id"), str) or not backup["backup_id"]:
        raise ValueError("no backup id")
    try:
        when = _date(backup)
    except (KeyError, TypeError, ValueError) as err:
        raise ValueError(f"date unreadable ({err})") from None
    agents = _agents(backup)
    row = {
        "backup_id": backup["backup_id"],
        "name": str(backup.get("name") or ""),
        "date": backup["date"],
        "age_days": round((now - when).total_seconds() / 86400, 2),
        "size": max((int(a.get("size") or 0) for a in agents.values()), default=0),
        "agents": sorted(agents),
        "automatic": backup.get("with_automatic_settings") is True,
    }
    return row, now - when


def _keep_reason(row: dict, age: dt.timedelta, days: int) -> str | None:
    if row["automatic"]:
        return "automatic"
    if row["agents"] != [LOCAL]:
        return "a copy off the VM"
    if row["name"].strip().lower().startswith(KEEP_PREFIX):
        return "keep- name"
    if age < dt.timedelta(days=days):
        return f"under {days} days old"
    return None


def plan(info: dict, days: int, now: dt.datetime) -> dict:
    """What the sweep removes from Core's `backup/info` reply, what it keeps and why, and the reason
    it removes nothing when there is one. Pure: reads nothing, removes nothing."""
    remove, kept, fresh = [], [], False
    for backup in info["backups"]:
        try:
            row, age = _read(backup, now)
        except ValueError as err:
            kept.append({"backup_id": backup.get("backup_id"), "name": backup.get("name"), "date": backup.get("date"), "reason": f"unreadable: {err}"})
            continue
        reason = _keep_reason(row, age, days)
        row["reason"] = reason or f"over {days} days old"
        if reason:
            kept.append(row)
        else:
            remove.append((age, row))
        fresh = fresh or (row["automatic"] and dt.timedelta(0) <= age <= dt.timedelta(days=FRESH_AUTOMATIC_DAYS) and bool(set(row["agents"]) - {LOCAL}))
    remove = [row for _age, row in sorted(remove, key=lambda r: r[0], reverse=True)]
    if info.get("agent_errors"):
        refused = "backup locations failed to answer: " + ", ".join(sorted(info["agent_errors"]))
    elif not fresh:
        refused = f"no automatic backup from the last {FRESH_AUTOMATIC_DAYS} days reached a location off the VM"
    else:
        refused = None
    return {"days": days, "remove": remove, "kept": kept, "refused": refused}


def _names(rows: list[dict]) -> str:
    names = [r["name"] or r["backup_id"] for r in rows]
    return ", ".join(names[:TITLE_NAMES]) + (f" and {len(names) - TITLE_NAMES} more" if len(names) > TITLE_NAMES else "")


def _delete(ws, backup_id: str) -> str | None:
    """None when Core removed it with no location error, else what went wrong."""
    try:
        answer = ws.call("backup/delete", backup_id=backup_id)
    except Exception as err:
        return f"{type(err).__name__}: {err}"
    errors = (answer or {}).get("agent_errors") if isinstance(answer, dict) else None
    return f"location errors: {', '.join(sorted(errors))}" if errors else None


def sweep(ws, list_slugs, days: int, now: dt.datetime, begun=lambda row: None) -> list[dict]:
    """Remove what `plan` selects, one `backup/delete` per id. `list_slugs` reads the slugs the
    Supervisor lists (what `ha backups list` shows) and raises when it cannot. `begun` records each
    removal before it is asked for, so a run stopped partway can still name it. Returns findings: the
    removals by name, and a warning naming every backup whose removal is not proven."""
    p = plan(ws.call("backup/info"), days, now)
    if not p["remove"]:
        return []
    if p["refused"]:
        return [finding("backup_sweep", "warn", f"Backup sweep removed nothing: {p['refused']}", value=p)]
    before = set(list_slugs())
    halted = None
    for row in p["remove"]:
        if row["backup_id"] not in before:
            row["outcome"] = "not in the Supervisor's list"
            continue
        if halted is None:
            try:
                begun(row)
            except Exception as err:
                # no removal without its journal line; those already made are still confirmed and named
                halted = f"not asked: the removal could not be journaled ({type(err).__name__}: {err})"
        if halted is not None:
            row["outcome"] = halted
            continue
        row["outcome"] = _delete(ws, row["backup_id"])
    try:
        after = set(list_slugs())
    except Exception as err:
        after = None
        unconfirmed = f"removal unconfirmed: the Supervisor's list could not be read ({type(err).__name__}: {err})"
    for row in p["remove"]:
        if row["outcome"] is None:
            row["outcome"] = unconfirmed if after is None else ("still listed" if row["backup_id"] in after else "removed")
    gone = [r for r in p["remove"] if r["outcome"] == "removed"]
    left = [r for r in p["remove"] if r["outcome"] != "removed"]
    out = []
    if gone:
        size = f"{sum(r['size'] for r in gone) / 1e9:.1f} GB"
        out.append(finding("backup_sweep", "info", f"Backup sweep removed {len(gone)} over {days} days old ({size}): {_names(gone)}", value=gone))
    if left:
        detail = "; ".join(f"{r['name']} ({r['backup_id']}): {r['outcome']}" for r in left)
        out.append(finding("backup_sweep", "warn", f"Backup sweep did not prove {len(left)} removed: {_names(left)}", detail, left))
    return out
