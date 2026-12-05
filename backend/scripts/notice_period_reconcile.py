"""CLI: dry-run by default; requires both --apply and NOTICE_PERIOD_ENABLED=1 to write.
Run from backend: python scripts/notice_period_reconcile.py --tenant sds
"""
import argparse
import os
from uuid import uuid4
from pymongo.errors import DuplicateKeyError
from datetime import datetime, timezone
from bson import ObjectId
from app import create_app
from app.extensions import get_db
from app.services.notice_period_service import (
    local_today,
    terminal_update,
    parse_day,
    validate_schedule,
    notice_separation_confirmed,
)


def eligible_separation(employee, today):
    # A worker must never permanently separate an employee
    # using malformed, cancelled or future notice dates.
    if not employee or employee.get('is_deleted') is True:
        return False

    status = employee.get('notice_status')

    if status not in (
        'scheduled',
        'serving',
        'due_for_alumni',
        'completed',
    ):
        return False

    try:
        deadline = parse_day(employee.get('last_working_day'))

        if deadline >= today:
            return False

        if status != 'completed':
            validate_schedule(
                employee.get('resignation_date'),
                employee.get('notice_start_date'),
                employee.get('last_working_day'),
            )

    except (ValueError, TypeError):
        return False

    return notice_separation_confirmed(
        employee, today
    )


def terminal_state_consistent(employee):
    if not employee:
        return False

    return (
        employee.get('is_alumni') is True
        and employee.get('is_active') is False
        and employee.get('active') is False
        and employee.get('skip_login') is True
        and employee.get('notice_status') == 'completed'
        and bool(employee.get('notice_completed_at'))
        and employee.get('last_working_date')
            == employee.get('last_working_day')
        and all(
            str(employee.get(field) or '').strip().lower()
                == 'resigned'
            for field in (
                'status',
                'employment_status',
                'employee_status',
                'exit_type',
            )
        )
    )


def run(argv=None, app=None, scheduled=False):
    parser = argparse.ArgumentParser()
    parser.add_argument('--tenant', required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    tenant = args.tenant.strip()
    if not tenant:
        parser.error('--tenant is required')

    app = app if app is not None else create_app()
    with app.app_context():
        db = get_db()
        today = local_today().isoformat()
        base = {
            'tenant_id': tenant,
            'last_working_day': {
                '$lt': today,
                '$type': 'string',
            },
            'is_deleted': {'$ne': True},
            'notice_status': {
                '$in': [
                    'scheduled',
                    'serving',
                    'due_for_alumni',
                    'completed',
                ]
            },
        }
        rows = list(db.employees.find(base))
        print('Tenant:', tenant, 'Due/retry candidates:', len(rows),
              'Today:', today, 'Apply:', args.apply)
        if not args.apply:
            print('DRY RUN. No writes performed.')
            return
        permitted = (
            os.getenv('NOTICE_LIFECYCLE_WORKER') == '1' if scheduled
            else os.getenv('NOTICE_PERIOD_ENABLED') == '1'
        )
        if not permitted:
            raise SystemExit('Refusing to apply: explicit notice reconciliation permission required')

        # Fail closed until a unique event key exists. Without it concurrent
        # upserts could create duplicate transition audit records.
        event_key = [('tenant_id', 1), ('employee_id', 1), ('event', 1)]
        indexes = list(db.notice_period_events.list_indexes())
        if not any(
            bool(index.get('unique'))
            and list(index.get('key', {}).items()) == event_key
            for index in indexes
        ):
            raise SystemExit(
                'Refusing to apply: unique notice-period event index missing. '
                'Complete the separate audited index setup before activation.'
            )

        # _id is uniquely indexed in every MongoDB collection. A tenant-wide
        # persistent claim prevents simultaneous workers on different hosts.
        # Deliberately NO automatic lock stealing: if a worker dies, an
        # operator must investigate and release the stale lock manually.
        owner = uuid4().hex
        lock_key = 'notice_period_reconcile:' + tenant
        try:
            db.notice_period_reconcile_locks.insert_one({
                '_id': lock_key,
                'owner': owner,
                'tenant_id': tenant,
                'acquired_at': datetime.now(timezone.utc),
            })
        except DuplicateKeyError:
            raise SystemExit(
                'Refusing to apply: another reconciliation worker holds '
                'the tenant lock (or a stale lock needs review).'
            )
        try:
            from app.routes.crud import (
                deactivate_employee_login_user,
                deactivate_employee_celebrations,
                find_employee_user,
            )
            from flask import g
            g.current_user = {
                '_id': 'notice-period-system', 'tenant_id': tenant,
                'name': 'Notice Period Scheduler', 'roles': ['admin'],
            }
            g.tenant_id = tenant
            failures = 0
            transitioned = 0
            retried = 0
            for row in rows:
                employee_id = row['_id']
                event_filter = {
                    'tenant_id': tenant,
                    'employee_id': str(employee_id),
                    'event': 'automatic_alumni_transition',
                }
                try:
                    # Re-read to avoid processing an exit cancelled since the scan.
                    employee = db.employees.find_one({
                        '_id': employee_id,
                        'tenant_id': tenant,
                        'is_deleted': {'$ne': True},
                    })
                    if not employee:
                        continue

                    if employee.get('last_working_day') != row.get('last_working_day'):
                        continue

                    if not eligible_separation(
                        employee, parse_day(today)
                    ):
                        if employee.get('notice_status') in (
                            'scheduled',
                            'serving',
                            'due_for_alumni',
                            'completed',
                        ):
                            raise RuntimeError(
                                'Notice dates require HR review'
                            )
                        continue

                    existing_event = db.notice_period_events.find_one(
                        event_filter, {'_id': 1}
                    )

                    if existing_event and terminal_state_consistent(employee):
                        # A previous audit event is not proof that login access
                        # remains disabled. Recheck the exact linked tenant account.
                        uid = employee.get('user_id')
                        account = db.users.find_one({
                            '_id': ObjectId(str(uid)), 'tenant_id': tenant,
                        }) if uid and ObjectId.is_valid(str(uid)) else None
                        if (account and account.get('is_active') is False
                                and str(account.get('status') or '').lower() == 'inactive'
                                and not db.auth_sessions.count_documents({
                                    'tenant_id': tenant, 'user_id': str(uid),
                                    'is_revoked': {'$ne': True},
                                })):
                            continue

                    # Employee status is reconciled first.
                    # Login linkage is validated separately afterward.

                    # Claim the terminal employee state BEFORE disabling access.
                    # A concurrent HR cancellation wins by changing the CAS fields;
                    # in that case no linked user or session is touched. Once the
                    # CAS succeeds, authentication guards reject this Alumni record
                    # while user/session cleanup is retried if interrupted.
                    now = datetime.now(timezone.utc)
                    if not terminal_state_consistent(employee):

                        exact = {
                            '_id': employee_id,
                            'tenant_id': tenant,
                            'is_deleted': {'$ne': True},
                            'notice_status': employee['notice_status'],
                            'last_working_day': employee['last_working_day'],
                            'notice_start_date': employee.get('notice_start_date'),
                            'resignation_date': employee.get('resignation_date'),
                            'is_alumni': employee.get('is_alumni'),
                            'notice_updated_at': employee.get('notice_updated_at'),
                            'updated_at': employee.get('updated_at'),
                            'user_id': employee.get('user_id'),
                            'exit_type': employee.get('exit_type'),
                        }

                        final = terminal_update(now)

                        # Preserve the original completion timestamp
                        # when recovering an inconsistent record.
                        if employee.get('notice_completed_at'):
                            final['notice_completed_at'] = (
                                employee['notice_completed_at']
                            )

                        final['last_working_date'] = (
                            employee['last_working_day']
                        )

                        result = db.employees.update_one(
                            exact, {'$set': final}
                        )

                        if result.matched_count != 1:
                            raise RuntimeError(
                                'Employee state changed during finalization'
                            )

                        if employee['notice_status'] == 'completed':
                            retried += 1
                        else:
                            transitioned += 1

                    else:
                        retried += 1

                    # Read the persisted terminal state before
                    # performing account-related cleanup.
                    employee = db.employees.find_one({
                        '_id': employee_id,
                        'tenant_id': tenant,
                        'is_deleted': {'$ne': True},
                    })

                    if not terminal_state_consistent(employee):
                        raise RuntimeError(
                            'Terminal employee state could not be verified'
                        )

                    # A missing or ambiguous login must not prevent
                    # valid employment separation. Keep the cleanup
                    # pending rather than disable an unverified account.
                    user = find_employee_user(db, employee)

                    if not user:
                        raise RuntimeError(
                            'Employee moved to Alumni; '
                            'linked login requires HR review'
                        )

                    if str(user.get('tenant_id')) != tenant:
                        raise RuntimeError(
                            'Employee moved to Alumni; '
                            'cross-tenant account cleanup rejected'
                        )

                    if (
                        not employee.get('user_id')
                        or str(user['_id']) != str(employee['user_id'])
                    ):
                        raise RuntimeError(
                            'Employee moved to Alumni; '
                            'canonical login linkage requires HR review'
                        )

                    # Cleanup may fail after finalization: completed employees
                    # without a completion event remain retry candidates. The
                    # auth guard rejects completed/Alumni users immediately.
                    deactivate_employee_login_user(db, employee)
                    user_id = str(user['_id'])
                    db.auth_sessions.update_many(
                        {'tenant_id': tenant, 'user_id': user_id, 'is_revoked': {'$ne': True}},
                        {'$set': {'is_revoked': True, 'revoked_at': now,
                                  'updated_at': now}},
                    )
                    account = db.users.find_one({'_id': user['_id'], 'tenant_id': tenant})
                    if not account or account.get('is_active') is not False:
                        raise RuntimeError('User deactivation not verified')
                    if str(account.get('status') or '').lower() != 'inactive':
                        raise RuntimeError('User status not inactive')
                    remaining = db.auth_sessions.count_documents({
                        'tenant_id': tenant, 'user_id': user_id, 'is_revoked': {'$ne': True},
                    })
                    if remaining:
                        raise RuntimeError('Unrevoked login sessions remain')

                    # Audit event occurs last; completed records without an event
                    # remain candidates on the next run if cleanup/audit fails.
                    updated = db.employees.find_one({
                        '_id': employee_id, 'tenant_id': tenant,
                    })
                    if not updated:
                        raise RuntimeError('Finalized employee not found')
                    deactivate_employee_celebrations(db, updated)
                    db.notice_period_events.update_one(
                        event_filter,
                        {'$setOnInsert': {
                            **event_filter, 'at': datetime.now(timezone.utc),
                            'actor_user_id': 'notice-period-system',
                        }},
                        upsert=True,
                    )
                except Exception as exc:
                    failures += 1
                    print('FAILED employee transition:', type(exc).__name__, str(exc))
            print('Transitioned:', transitioned, 'Retried:', retried,
                  'Failed:', failures)
            if failures:
                raise SystemExit(1)
        finally:
            # Release only the claim owned by this process. A crashed process
            # leaves its lock for explicit inspection instead of unsafe steal.
            db.notice_period_reconcile_locks.delete_one({
                '_id': lock_key, 'owner': owner,
            })

if __name__ == '__main__':
    run()
