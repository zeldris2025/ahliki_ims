"""Brings till sales into the IMS within seconds of the till closing them.

Every LS_CENTRAL_WATCH_SECONDS it asks LS Central for the till transactions whose ReplicationCounter
is higher than the last one seen. LS Central raises that counter on every transaction it receives
or changes, so the question is tiny (usually a few rows, under half a second) and a new sale is
imported as soon as it shows up. LS Central has no way to push till sales to the IMS: the till
transactions are not among the tables Business Central sends webhooks for, and webhooks are only
sent every 30 seconds or so anyway.

Only one process watches: the one holding WATCH_LOCK (the operating system frees it if that
process dies, and another worker takes over). The regular sync (auto_sync) still runs every few
minutes and catches anything the watch missed, such as sales while the IMS was off.
"""
import logging
import tempfile
import threading
import time
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections

from .client import LsCentralError, is_configured
from .tills import HEADER_FIELDS, import_sales

try:
    import fcntl
except ImportError:     # Windows (development): every process watches, which is harmless
    fcntl = None

logger = logging.getLogger(__name__)

WATCH_LOCK = Path(tempfile.gettempdir()) / 'ahliki-ls-central-watch.lock'
HEARTBEAT = Path(tempfile.gettempdir()) / 'ahliki-ls-central-watch.beat'
TAKE_OVER_SECONDS = 30      # how often the other processes check whether the watcher is gone

_started = False
_start_lock = threading.Lock()


def interval_seconds():
    return float(getattr(settings, 'LS_CENTRAL_WATCH_SECONDS', 0) or 0)


def is_live(now=None):
    """Whether a watcher has checked LS Central in the last minute (for the dispatch bar)."""
    if interval_seconds() <= 0:
        return False
    try:
        beat = HEARTBEAT.stat().st_mtime
    except OSError:
        return False
    return (now or time.time()) - beat < max(60, interval_seconds() * 4)


def newest_counter(client):
    rows = client.analytics('lscTransactionHeaders', {
        '$top': '1', '$orderby': 'ReplicationCounter desc', '$select': 'ReplicationCounter'})
    return int(rows[0]['ReplicationCounter']) if rows else 0


def check(client, after, matcher=None):
    """Import the sales among the transactions LS Central received or changed after counter `after`.
    Returns (the new counter, how many invoices were added). Raises LsCentralError when LS Central
    can't be reached; the counter is then kept, so the next check asks again."""
    rows = client.analytics('lscTransactionHeaders', {
        '$filter': f'ReplicationCounter gt {int(after)}',
        '$select': HEADER_FIELDS + ',ReplicationCounter'})
    if not rows:
        return after, 0
    added = import_sales(client, rows, matcher)
    return max(int(r.get('ReplicationCounter') or 0) for r in rows), added


def _beat():
    try:
        HEARTBEAT.touch()
    except OSError:
        pass


def _hold_lock():
    """Block until this process holds WATCH_LOCK (kept open for the life of the process)."""
    if fcntl is None:
        return None
    lock = open(WATCH_LOCK, 'a')
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except OSError:
            time.sleep(TAKE_OVER_SECONDS)


def _run():
    from .client import LsCentralClient
    from .sync import DatabaseBusy, ProductMatcher
    lock = _hold_lock()     # noqa: F841 — held until the process ends
    logger.info('LS Central till watch: checking every %s seconds.', interval_seconds())
    client, counter, stop = None, None, threading.Event()
    while not stop.wait(interval_seconds()):
        try:
            close_old_connections()
            if not is_configured():
                continue
            client = client or LsCentralClient.from_settings()
            if counter is None:     # starting: everything before now is the regular sync's job
                counter = newest_counter(client)
                _beat()
                continue
            counter, added = check(client, counter, ProductMatcher(client))
            _beat()
            if added:
                logger.info('LS Central till watch: %s new till sale%s imported.', added, 's' if added != 1 else '')
        except (LsCentralError, DatabaseBusy) as exc:
            logger.warning('LS Central till watch: %s', exc)
        except Exception:   # never let the thread die
            logger.exception('LS Central till watch failed')
            client = None
        finally:
            close_old_connections()


def start():
    global _started
    from inventory.auto_refresh import is_serving_process
    with _start_lock:
        if _started or interval_seconds() <= 0 or not is_serving_process():
            return
        _started = True
    threading.Thread(target=_run, name='ls-central-till-watch', daemon=True).start()
