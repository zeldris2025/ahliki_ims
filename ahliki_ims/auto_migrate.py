"""Brings the database up to date when the site starts, before it answers anyone.

Azure's own way of starting a Django site does not run migrations, so an update with new tables would show
"Server Error (500)" until someone ran `manage.py migrate` by hand. wsgi.py calls run() instead, however the
site is started. AUTO_MIGRATE=0 turns it off.
"""
import logging
import os
import tempfile
from contextlib import contextmanager

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

logger = logging.getLogger(__name__)

LOCK_ID = 7254631   # any fixed number: whoever holds it is updating this database


def pending():
    executor = MigrationExecutor(connection)
    return [str(migration) for migration, _ in executor.migration_plan(executor.loader.graph.leaf_nodes())]


@contextmanager
def _one_at_a_time():
    """Several gunicorn workers (and Azure instances) start together: one updates, the others wait for it."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_lock(%s)', [LOCK_ID])
        try:
            yield
        finally:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [LOCK_ID])
        return
    try:
        import fcntl
    except ImportError:   # Windows: a single process
        yield
        return
    with open(os.path.join(tempfile.gettempdir(), 'ahliki_ims_migrate.lock'), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run():
    """Never stops the site from starting: a problem is logged, and the site runs as it did before."""
    if os.environ.get('AUTO_MIGRATE', '1').strip().lower() in ('0', 'false', 'no', 'off'):
        return
    try:
        if not pending():
            return
        with _one_at_a_time():
            waiting = pending()   # another worker may have just done it
            if waiting:
                logger.info('Updating the database: %s', ', '.join(waiting))
                call_command('migrate', interactive=False, verbosity=1)
                logger.info('Database updated.')
    except Exception:
        logger.exception('The database could not be updated at start-up')
    finally:
        connection.close()   # not shared with processes gunicorn forks from this one
