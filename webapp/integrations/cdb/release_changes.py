"""Select and describe the mapped changes included in a namespace release."""

from collections import defaultdict

from sqlalchemy import exists, insert, or_, select, text

from webapp.integrations.cdb import get_cdb_mappings, get_field_mapping
from webapp.integrations.cdb.attribute_changes import object_table, parse_value
from webapp.models.ns.cdb import CDBChange, CDBChangeEvent

CHANGE_TYPES = {
    'rider_stats': 'Rider Stats',
    'rider_attributes': 'Rider Attributes',
    'rider_identity': 'Rider Identity',
}
RIDER_IDENTITY_FIELDS = {'first_cycling_id', 'pcs_slug'}


def _change_type(entity, field):
    if entity != 'rider':
        key = f'{entity}_attributes'
        return key, key.replace('_', ' ').title()
    if field.startswith('stat_'):
        key = 'rider_stats'
    elif field in RIDER_IDENTITY_FIELDS:
        key = 'rider_identity'
    else:
        key = 'rider_attributes'
    return key, CHANGE_TYPES[key]


def load_changes(conn, pcm_version, release_id, *, draft):
    """Load the draft candidates or the recorded contents of a built release."""
    config = get_cdb_mappings()['PCM_VERSION_MAPPINGS'].get(pcm_version.upper())
    if config is None:
        raise ValueError(f'Unsupported PCM version: {pcm_version}')
    mappings = {}
    changes, events = CDBChange.__table__, CDBChangeEvent.__table__
    releases = select(events.c.release_id).where(
        events.c.change_id == changes.c.id, events.c.event_type == 'released',
    )
    assigned = exists(releases.where(events.c.release_id == release_id))
    rows = conn.execute(select(changes, assigned.label('assigned')).where(
        changes.c.status == 'approved', changes.c.applied_at.is_not(None),
        or_(assigned, ~exists(releases)) if draft else assigned,
    ).order_by(changes.c.applied_at, changes.c.id)).mappings()

    result = []

    def add_change(row, entity, field):
        if entity not in config:
            return
        if entity not in mappings:
            mappings[entity] = get_field_mapping(pcm_version, entity)
        mapping = mappings[entity]
        source = mapping['fields'].get(field)
        if not source or field == 'id':
            return
        key, label = _change_type(entity, field)
        result.append(dict(row, entity_type=entity, attribute_name=field, change_type=key,
                           change_type_label=label, cdb_table=mapping['cdb_table_name'],
                           cdb_column=source, cdb_id_column=mapping['fields']['id']))

    for row in rows:
        add_change(row, row['entity_type'], row['attribute_name'])

    stat_filter = '(release_id = :release_id OR COALESCE(release_id, 0) = 0)' if draft else 'release_id = :release_id'
    for row in conn.execute(text(f'''
        SELECT id, rider_id AS entity_id, stat_name, original_value AS before_value,
               final_value AS after_value, release_id = :release_id AS assigned
        FROM stat_changes
        WHERE is_approved IS TRUE AND {stat_filter}
        ORDER BY id
    '''), {'release_id': release_id}).mappings():
        field = row['stat_name'].strip().lower()
        if not field.startswith('stat_'):
            field = f'stat_{field}'
        add_change(dict(row, operation='update', legacy_stat=True), 'rider', field)

    return result


def assign_changes(conn, release_id, changes, actor_id):
    """Record the selected snapshot in the transaction that builds the release."""
    stat_ids = [row['id'] for row in changes if row.get('legacy_stat') and not row['assigned']]
    if stat_ids:
        assigned_ids = conn.execute(text('''
            UPDATE stat_changes SET release_id = :release_id
            WHERE id = ANY(:ids) AND is_approved IS TRUE AND COALESCE(release_id, 0) = 0
            RETURNING id
        '''), {'ids': stat_ids, 'release_id': release_id}).scalars().all()
        if len(assigned_ids) != len(stat_ids):
            raise ValueError('Approved stats changed while building the release. Try again.')
    events = [
        {'change_id': row['id'], 'event_type': 'released', 'release_id': release_id,
         'actor_id': actor_id, 'context': {'change_type': row['change_type']}}
        for row in changes if not row.get('legacy_stat') and not row['assigned']
    ]
    if events:
        conn.execute(insert(CDBChangeEvent.__table__), events)


def load_stat_deltas(conn, release_id, changes):
    """Compare final exported values to the last recorded release or first edit."""
    by_rider = defaultdict(dict)
    for row in changes:
        if row['change_type'] != 'rider_stats':
            continue
        stat = row['attribute_name'].removeprefix('stat_')
        entry = by_rider[row['entity_id']].setdefault(
            stat, {'before': row['before_value'], 'baseline': 'First recorded edit',
                   'cdb_column': row['cdb_column']},
        )
        # load_changes orders edits in the same sequence used by mapped_updates.
        entry['after'] = row['after_value']
    if not by_rider:
        return {}

    previous = conn.execute(text("""
        WITH history AS (
            SELECT rider_id, regexp_replace(lower(trim(stat_name)), '^stat_', '') AS stat,
                   final_value::text AS final_value, release_id, TRUE AS legacy, NULL AS applied_at, id
            FROM stat_changes
            WHERE rider_id = ANY(:rider_ids) AND is_approved IS TRUE AND release_id < :release_id
            UNION ALL
            SELECT c.entity_id, substr(c.attribute_name, 6), c.after_value, e.release_id, FALSE, c.applied_at, c.id
            FROM cdb_changes c
            JOIN cdb_change_events e ON e.change_id = c.id AND e.event_type = 'released'
            WHERE c.entity_type = 'rider' AND c.entity_id = ANY(:rider_ids)
              AND left(c.attribute_name, 5) = 'stat_' AND c.status = 'approved'
              AND e.release_id < :release_id
        )
        SELECT DISTINCT ON (h.rider_id, h.stat) h.rider_id, h.stat, h.final_value, r.version
        FROM history h
        JOIN releases r ON r.id = h.release_id
        WHERE r.status <> 'draft' OR EXISTS (
            SELECT 1 FROM release_files f WHERE f.release_id = r.id AND f.file_type IN ('cdb', 'cdb_sqlite')
        )
        ORDER BY h.rider_id, h.stat, h.release_id DESC, h.legacy DESC, h.applied_at DESC, h.id DESC
    """), {'rider_ids': list(by_rider), 'release_id': release_id}).mappings()
    for row in previous:
        entry = by_rider[row['rider_id']].get(row['stat'])
        if entry is not None:
            entry['before'] = row['final_value']
            entry['baseline'] = f"Release {row['version']}"

    for stats in by_rider.values():
        for entry in stats.values():
            before, after = entry['before'], entry['after']
            entry['after'] = int(after) if after is not None else None
            entry['delta'] = int(after) - int(before) if before is not None and after is not None else None
    return by_rider


def released_pcs_rider_ids(conn):
    """Keep automatically derived slugs from overwriting reviewed identity edits."""
    return set(conn.execute(
        select(CDBChange.entity_id).join(CDBChangeEvent).where(
            CDBChange.entity_type == 'rider', CDBChange.attribute_name == 'pcs_slug',
            CDBChangeEvent.event_type == 'released',
        ).distinct()
    ).scalars())


def mapped_updates(changes):
    """Translate recorded approved values to SQLite column updates."""
    updates = defaultdict(dict)
    for row in changes:
        if row['operation'] != 'update':
            raise ValueError(f"Unsupported release change operation: {row['operation']}")
        value = row['after_value']
        if not row.get('legacy_stat'):
            column = object_table(row['entity_type']).c[row['attribute_name']]
            value = parse_value(column, value)
        updates[(row['cdb_table'], row['cdb_id_column'])][(row['entity_id'], row['cdb_column'])] = value
    return updates


def type_labels(keys):
    keys = set(keys)
    labels = [label for key, label in CHANGE_TYPES.items() if key in keys]
    labels.extend(
        'Other CDB Changes' if key == 'other' else key.replace('_', ' ').title()
        for key in sorted(keys - CHANGE_TYPES.keys())
    )
    return ', '.join(labels)
