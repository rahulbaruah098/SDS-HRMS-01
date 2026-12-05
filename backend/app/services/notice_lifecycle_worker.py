"""Opt-in, periodic notice reconciliation in the serving process."""
import os
from threading import Lock, Thread, Event
from app.extensions import get_db


def enabled(app):
    return (
        not app.config.get('TESTING')
        and os.getenv('YOURCOMATE_TEST_ISOLATION') != '1'
        and os.getenv('NOTICE_LIFECYCLE_WORKER') == '1'
    )


def run_once(app):
    if not enabled(app):
        return 0
    from notice_lifecycle_daily import tenants_from_db, required_event_index
    from scripts.notice_period_reconcile import run

    with app.app_context():
        db = get_db()
        if not required_event_index(db):
            raise RuntimeError('Notice lifecycle unique audit index missing; explicit setup required')
        tenants = tenants_from_db(db)

    failures = 0
    for tenant in tenants:
        if not enabled(app):
            break
        try:
            run(['--tenant', tenant, '--apply'], app=app, scheduled=True)
        except (Exception, SystemExit):
            failures += 1
            app.logger.exception('Notice reconciliation failed for tenant=%s', tenant)
    return failures


def start_worker(app):
    if not enabled(app) or app.extensions.get('notice_lifecycle_worker_registered'):
        return
    app.extensions['notice_lifecycle_worker_registered'] = True
    startup_lock = Lock()

    @app.before_request
    def ensure_notice_worker_started():
        if not enabled(app):
            return
        pid = os.getpid()
        with startup_lock:
            state = app.extensions.get('notice_lifecycle_worker')
            if state and state['pid'] == pid and state['thread'].is_alive():
                return
            stop = Event()

            def loop():
                while not stop.is_set() and enabled(app):
                    try:
                        run_once(app)
                    except Exception:
                        app.logger.exception('Notice lifecycle reconciliation failed; will retry')
                    stop.wait(60)

            thread = Thread(target=loop, name='notice-lifecycle', daemon=True)
            app.extensions['notice_lifecycle_worker'] = {
                'pid': pid, 'thread': thread, 'stop': stop,
            }
            thread.start()
