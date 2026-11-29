"""Persistence and target validation for namespace data management groups."""

import re

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from webapp.models.ns.base import DataManagerGroup, DataManagerGroupEvent, DataManagerGroupItem

groups = DataManagerGroup.__table__
items = DataManagerGroupItem.__table__
events = DataManagerGroupEvent.__table__
TARGET_KINDS = {'rider': ('rider',), 'race': ('race', 'firstcycling_race')}
MAX_SELECTION = 250


def parse_targets(raw, object_type):
    kinds = TARGET_KINDS[object_type]
    values = raw.split(',')
    if len(values) > MAX_SELECTION:
        raise ValueError(f'Select at most {MAX_SELECTION} records at a time.')
    targets = []
    for value in values:
        parts = value.strip().split(':')
        kind, identifier = parts if len(parts) == 2 else (kinds[0], parts[0])
        if (len(parts) > 2 or kind not in kinds or not re.fullmatch(r'[0-9]{1,10}', identifier)
                or not 0 < int(identifier) <= 2147483647):
            raise ValueError('Select records of the group’s object type.')
        targets.append((kind, int(identifier)))
    return list(dict.fromkeys(targets))


def group_list(conn, object_types, status):
    return conn.execute(select(
        groups, func.count(items.c.id).label('record_count'),
    ).outerjoin(items, groups.c.id == items.c.group_id).where(
        groups.c.object_type.in_(object_types), groups.c.status == status,
    ).group_by(groups.c.id).order_by(groups.c.id.desc())).mappings().all()


def group_by_id(conn, group_id, lock=False):
    statement = select(groups).where(groups.c.id == group_id)
    if lock:
        statement = statement.with_for_update()
    return conn.execute(statement).mappings().first()


def group_items(conn, group_id):
    return conn.execute(select(items).where(items.c.group_id == group_id).order_by(items.c.id)).mappings().all()


def log_event(conn, group_id, actor_id, action, count=None):
    conn.execute(events.insert().values(group_id=group_id, actor_id=actor_id, action=action, record_count=count))


def add_targets(conn, group, targets, actor_id):
    if not targets:
        return 0
    statement = insert(items).values([
        dict(group_id=group['id'], object_type=group['object_type'], target_kind=kind,
             target_id=identifier, added_by_id=actor_id)
        for kind, identifier in targets
    ]).on_conflict_do_nothing(
        constraint='uq_data_manager_group_target',
    )
    count = conn.execute(statement).rowcount
    if count:
        log_event(conn, group['id'], actor_id, 'added', count)
    return count
