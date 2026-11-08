"""The backup sweep. A backup Home Assistant's automatic schedule did not make (a hand-named
pre-change backup, an update's backup) is a short-lived rollback point: nothing else ever removes
it. Each night those older than `backup_sweep_days` are removed one at a time, each by its own id
through Core's `backup/delete`, and the Supervisor's list is read again to confirm each is gone.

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
    return dt.datetime.fromisoformat(str(backup["date"]).replace("Z", "+00:00"))


def _size(backup: dict) -> int:
    return max((int(a.get("size") or 0) for a in (backup.get("agents") or {}).values()), default=0)


def _row(backup: dict, now: dt.datetime, reason: str) -> dict:
    return {
        "backup_id": backup.get("backup_id"),
        "name": backup.get("name") or "",
        "date": backup.get("date"),
        "age_days": round((now - _date(backup)).total_seconds() / 86400, 2),
        "size": _size(backup),
        "agents": sorted(backup.get("agents") or {}),
        "reason": reason,
    }


def _keep_reason(backup: dict, days: int, now: dt.datetime) -> str | None:
    if backup.get("with_automatic_settings") is True:
        return "automatic"
    if set(backup.get("agents") or {}) != {LOCAL}:
        return "a copy off the VM"
    if (backup.get("name") or "").startswith(KEEP_PREFIX):
        return "keep- name"
    if now - _date(backup) < dt.timedelta(days=days):
        return f"under {days} days old"
    return None


def plan(backups: list[dict], days: int, now: dt.datetime) -> dict:
    """What the sweep removes from Core's `backup/info` list, what it keeps and why, and the reason
    it removes nothing when there is one. Pure: reads nothing, removes nothing."""
    remove, kept = [], []
    for backup in sorted(backups, key=_date):
        reason = _keep_reason(backup, days, now)
        (kept if reason else remove).append(_row(backup, now, reason or f"over {days} days old"))
    fresh = [b for b in backups if b.get("with_automatic_settings") is True and now - _date(b) <= dt.timedelta(days=FRESH_AUTOMATIC_DAYS) and set(b.get("agents") or {}) - {LOCAL}]
    refused = None if fresh else f"no automatic backup from the last {FRESH_AUTOMATIC_DAYS} days reached a location off the VM"
    return {"days": days, "remove": remove, "kept": kept, "refused": refused}


def _gb(size: int) -> str:
    return f"{size / 1e9:.1f} GB"


def sweep(ws, list_slugs, days: int, now: dt.datetime) -> list[dict]:
    """Remove what `plan` selects, one `backup/delete` per id, then confirm against the Supervisor's
    list (`list_slugs`, the slugs `ha backups list` shows). Returns findings: the removals by name,
    and a warning for any backup still listed or any call refused."""
    p = plan(ws.call("backup/info")["backups"], days, now)
    if not p["remove"]:
        return []
    if p["refused"]:
        return [finding("backup_sweep", "warn", f"Backup sweep removed nothing: {p['refused']}", value=p)]
    errors = {}
    for row in p["remove"]:
        try:
            ws.call("backup/delete", backup_id=row["backup_id"])
        except Exception as err:
            errors[row["backup_id"]] = f"{type(err).__name__}: {err}"
    still = set(list_slugs())
    gone = [r for r in p["remove"] if r["backup_id"] not in still]
    left = [r for r in p["remove"] if r["backup_id"] in still]
    out = []
    if gone:
        names = [r["name"] or r["backup_id"] for r in gone]
        shown = ", ".join(names[:TITLE_NAMES]) + (f" and {len(names) - TITLE_NAMES} more" if len(names) > TITLE_NAMES else "")
        size = _gb(sum(r["size"] for r in gone))
        out.append(finding("backup_sweep", "info", f"Backup sweep removed {len(gone)} over {days} days old ({size}): {shown}", value=gone))
    if left:
        detail = "; ".join(f"{r['name']} ({r['backup_id']}): {errors.get(r['backup_id'], 'still listed')}" for r in left)
        out.append(finding("backup_sweep", "warn", f"Backup sweep could not remove {len(left)}", detail, left))
    return out
