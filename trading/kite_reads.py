"""Coalesce instrument downloads and pace historical reads across local workers."""
import fcntl
import json
import os
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def coordinate_reads(kite, user_id, directory=None):
    root = Path(directory or Path.home() / ".cache" / "trading-kite") / str(int(user_id))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    instruments, history = kite.instruments, kite.historical_data

    def catalog(exchange=None):
        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        if exchange not in ("NFO", "NSE") or (now.hour, now.minute) < (8, 45):
            return instruments(exchange)
        path = root / (exchange + ".json")
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                stamp, rows = json.loads(path.read_text())
                if stamp == str(now.date()) and rows:
                    for row in rows:
                        if row.get("expiry"):
                            row["expiry"] = date.fromisoformat(row["expiry"])
                    return rows
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            rows = instruments(exchange)
            if rows:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps([str(now.date()), rows], default=date.isoformat))
                os.replace(tmp, path)
            return rows

    def wait_for_history_slot():
        with (root / "history.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            lock.seek(0)
            try:
                delay = float(lock.read()) - time.monotonic()
            except ValueError:
                delay = 0
            if 0 < delay <= .36:
                time.sleep(delay)
            lock.seek(0)
            lock.truncate()
            lock.write(str(time.monotonic() + .36))
            lock.flush()

    def paced(*args, **kwargs):
        from kiteconnect.exceptions import NetworkException
        wait_for_history_slot()
        try:
            return history(*args, **kwargs)
        except NetworkException as exc:
            if "kt-common" not in str(exc).lower():
                raise
            time.sleep(0.5)
            wait_for_history_slot()
            return history(*args, **kwargs)

    kite.instruments = catalog
    kite.historical_data = paced
