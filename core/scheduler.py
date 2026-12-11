"""Scheduled job & hiring-post searches (pure Python, zero external scheduler deps)."""

import json
import re
import threading
from datetime import datetime, timedelta

from scrapers import runner

FREQUENCIES = ("hourly", "every_6h", "every_12h", "daily", "weekly", "custom")
KINDS = ("jobs", "posts")
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _now_dt():
    return datetime.now().replace(microsecond=0)


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def validate_time(time_of_day):
    raw = (time_of_day or "09:00").strip()
    m = _TIME_RE.match(raw)
    if not m:
        raise ValueError("time_of_day must be HH:MM (24-hour)")
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def compute_next_run(frequency, time_of_day="09:00", day_of_week=0, interval_minutes=1440, now=None):
    """Return the next run timestamp (YYYY-MM-DD HH:MM:SS) strictly after `now`."""
    now = now or _now_dt()
    freq = (frequency or "daily").strip().lower()
    if freq not in FREQUENCIES:
        raise ValueError(f"Unknown frequency: {frequency}")
    hh, mm = map(int, validate_time(time_of_day).split(":"))

    if freq == "hourly":
        return _fmt(now + timedelta(hours=1))
    if freq == "every_6h":
        return _fmt(now + timedelta(hours=6))
    if freq == "every_12h":
        return _fmt(now + timedelta(hours=12))
    if freq == "custom":
        mins = max(5, int(interval_minutes or 60))
        return _fmt(now + timedelta(minutes=mins))
    if freq == "daily":
        candidate = now.replace(hour=hh, minute=mm, second=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return _fmt(candidate)
    # weekly: day_of_week 0=Monday .. 6=Sunday
    target_wd = int(day_of_week or 0) % 7
    days_ahead = (target_wd - now.weekday()) % 7
    candidate = (now + timedelta(days=days_ahead)).replace(hour=hh, minute=mm, second=0)
    if candidate <= now:
        candidate += timedelta(days=7)
    return _fmt(candidate)


def _row_to_dict(row):
    if not row:
        return None
    item = dict(row)
    item["enabled"] = bool(item.get("enabled"))
    item["params"] = json.loads(item.pop("params_json") or "{}")
    return item


def create_schedule(engine, name, kind="jobs", frequency="daily", time_of_day="09:00",
                    day_of_week=0, interval_minutes=1440, params=None, enabled=True):
    name = (name or "").strip()[:255]
    if not name:
        raise ValueError("Schedule name is required")
    kind = (kind or "jobs").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"Unknown schedule kind: {kind}")
    freq = (frequency or "daily").strip().lower()
    if freq not in FREQUENCIES:
        raise ValueError(f"Unknown frequency: {frequency}")
    tod = validate_time(time_of_day)
    mins = max(5, int(interval_minutes or 60)) if freq == "custom" else {
        "hourly": 60, "every_6h": 360, "every_12h": 720, "daily": 1440, "weekly": 10080
    }[freq]
    dow = int(day_of_week or 0) % 7
    next_run = compute_next_run(freq, tod, dow, mins) if enabled else None
    now_str = _fmt(_now_dt())
    _, sched_id = engine.execute(
        "INSERT INTO schedules (name, kind, frequency, time_of_day, day_of_week, interval_minutes, "
        "params_json, enabled, next_run_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, kind, freq, tod, dow, mins, json.dumps(params or {}), 1 if enabled else 0, next_run, now_str),
    )
    return get_schedule(engine, sched_id)


def get_schedule(engine, schedule_id):
    return _row_to_dict(engine.fetchone("SELECT * FROM schedules WHERE id = ?", (schedule_id,)))


def list_schedules(engine):
    rows = engine.fetchall("SELECT * FROM schedules ORDER BY enabled DESC, id DESC")
    return [_row_to_dict(r) for r in rows]


def update_schedule(engine, schedule_id, name=None, kind=None, frequency=None, time_of_day=None,
                    day_of_week=None, interval_minutes=None, params=None, enabled=None):
    existing = get_schedule(engine, schedule_id)
    if not existing:
        return None
    freq = (frequency if frequency is not None else existing["frequency"]).strip().lower()
    if freq not in FREQUENCIES:
        raise ValueError(f"Unknown frequency: {freq}")
    tod = validate_time(time_of_day if time_of_day is not None else existing["time_of_day"])
    dow = int(day_of_week if day_of_week is not None else existing["day_of_week"]) % 7
    mins = int(interval_minutes if interval_minutes is not None else existing["interval_minutes"])
    is_enabled = existing["enabled"] if enabled is None else bool(enabled)

    values = {
        "frequency": freq,
        "time_of_day": tod,
        "day_of_week": dow,
        "interval_minutes": max(5, mins) if freq == "custom" else mins,
        "enabled": 1 if is_enabled else 0,
        "next_run_at": compute_next_run(freq, tod, dow, mins) if is_enabled else None,
    }
    if name is not None:
        clean = name.strip()[:255]
        if not clean:
            raise ValueError("Schedule name cannot be empty")
        values["name"] = clean
    if kind is not None:
        k = kind.strip().lower()
        if k not in KINDS:
            raise ValueError(f"Unknown schedule kind: {kind}")
        values["kind"] = k
    if params is not None:
        values["params_json"] = json.dumps(params)

    assignments = ", ".join(f"{col} = ?" for col in values)
    engine.execute(f"UPDATE schedules SET {assignments} WHERE id = ?", [*values.values(), schedule_id])
    return get_schedule(engine, schedule_id)


def delete_schedule(engine, schedule_id):
    rowcount, _ = engine.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
    return rowcount > 0


def trigger_schedule(engine, manager, schedule_id, now=None):
    """Validate and start a schedule right now using `manager`. Returns (schedule, params)."""
    sched = get_schedule(engine, schedule_id)
    if not sched:
        return None, None
    now_dt = now or _now_dt()
    overrides = sched.get("params") or {}
    if sched["kind"] == "posts":
        params = runner.resolve_posts_params(engine, overrides)
    else:
        params = runner.resolve_params(engine, overrides)

    manager.start(engine, params, kind=sched["kind"])
    next_run = (
        compute_next_run(sched["frequency"], sched["time_of_day"], sched["day_of_week"],
                         sched["interval_minutes"], now=now_dt)
        if sched["enabled"] else None
    )
    engine.execute(
        "UPDATE schedules SET last_run_at = ?, next_run_at = ?, last_status = ? WHERE id = ?",
        (_fmt(now_dt), next_run, "TRIGGERED", schedule_id),
    )
    return get_schedule(engine, schedule_id), params


class SearchScheduler:
    """Lightweight daemon thread checking due schedules every `poll_seconds`."""

    def __init__(self, engine_getter, manager, poll_seconds=30):
        self.engine_getter = engine_getter
        self.manager = manager
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._thread = None

    def tick(self, now=None):
        """Run at most one due schedule if browser/manager is idle. Returns triggered schedule id or None."""
        st = self.manager.status()
        if st.get("running") or st.get("browser_open"):
            return None
        now_dt = now or _now_dt()
        now_str = _fmt(now_dt)
        engine = self.engine_getter()
        due = engine.fetchone(
            "SELECT id FROM schedules WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "ORDER BY next_run_at ASC LIMIT 1",
            (now_str,),
        )
        if not due:
            return None
        try:
            trigger_schedule(engine, self.manager, due["id"], now=now_dt)
            return due["id"]
        except Exception as exc:  # noqa: BLE001 - record failure and advance next_run_at so it doesn't spin
            sched = get_schedule(engine, due["id"])
            next_run = compute_next_run(
                sched["frequency"], sched["time_of_day"], sched["day_of_week"],
                sched["interval_minutes"], now=now_dt,
            ) if sched else None
            engine.execute(
                "UPDATE schedules SET last_run_at = ?, next_run_at = ?, last_status = ? WHERE id = ?",
                (now_str, next_run, f"FAILED: {str(exc)[:180]}", due["id"]),
            )
            return None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(self.poll_seconds):
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - never kill scheduler thread
                pass
