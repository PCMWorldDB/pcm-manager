"""Queries for the namespace review overview and rider onboarding."""
from collections import defaultdict

from sqlalchemy import func, select, text

from webapp.integrations.cdb.attribute_changes import pending_review_query
from webapp.models.main.firstcycling import FirstCyclingRace, FirstCyclingRaceResult, FirstCyclingRider
from webapp.models.main.identity import RiderIdentity
from webapp.models.main.pcs import PcsRace, PcsRaceResult, PcsRider, PcsRiderResult
from webapp.models.ns.base import StatChange
from webapp.web.rider_views import ACTIVE_RIDER, ACTIVITY_CONDITIONS, DEFAULT_IDENTITY_REVIEW_FLAGS, activity_sql, identity_review_condition


def count_attribute_reviews(conn, entity_type):
    return conn.scalar(select(func.count()).select_from(pending_review_query(entity_type).subquery()))


def count_rider_reviews(conn, *, stats, activity):
    identity_condition, params = identity_review_condition(DEFAULT_IDENTITY_REVIEW_FLAGS)
    counts = {
        'identity': conn.scalar(text(f'SELECT count(*) FROM rider c WHERE {ACTIVE_RIDER} AND {identity_condition}'), params),
        'attributes': count_attribute_reviews(conn, 'rider'),
        'offboarding': 0,
    }
    if stats:
        counts['stats'] = conn.scalar(select(func.count()).select_from(StatChange).where(
            func.coalesce(StatChange.is_approved, False).is_(False),
        ))
    if activity:
        counts['offboarding'] = conn.scalar(text(f'''
            SELECT count(*) FROM rider c {activity_sql(conn)}
            WHERE {ACTIVE_RIDER} AND {ACTIVITY_CONDITIONS['inactive']}
        '''))
    return counts


def _name_key(name, normalize):
    return ' '.join(sorted(normalize(name or '').split()))


def onboarding_candidates(conn, session, namespace_id, year, gender, normalize):
    """Group race results by provider identity and compare them with this CDB."""
    roster = conn.execute(text("""
        SELECT c.id, c.first_cycling_id, to_jsonb(c)->>'pcs_slug' AS pcs_slug,
               COALESCE((to_jsonb(c)->>'pcs_slug_is_assumed')::boolean, FALSE) AS assumed,
               COALESCE(NULLIF(BTRIM(c.first_last_name), ''), CONCAT_WS(' ', c.first_name, c.last_name)) AS name
        FROM rider c
    """)).mappings().all()
    # Offboarded riders still have a CDB identity and should not be suggested again.
    known_ids = {rider['id'] for rider in roster}
    known_fc = {rider['first_cycling_id'] for rider in roster if rider['first_cycling_id']}
    known_pcs = {rider['pcs_slug'] for rider in roster if rider['pcs_slug'] and not rider['assumed']}
    known_names = {_name_key(rider['name'], normalize) for rider in roster}
    links = session.execute(select(RiderIdentity.firstcycling_id, RiderIdentity.pcs_slug).where(
        RiderIdentity.firstcycling_id.is_not(None), RiderIdentity.pcs_slug.is_not(None),
    )).all()
    pcs_to_fc = {slug: fc_id for fc_id, slug in links}
    for fc_id, slug in links:
        if fc_id in known_fc or slug in known_pcs:
            known_fc.add(fc_id)
            known_pcs.add(slug)

    candidates = {}
    pcs_result_names = defaultdict(set)

    def add(key, name, provider, race):
        candidate = candidates.setdefault(key, {'name': name, 'sources': set(), 'races': set()})
        candidate['sources'].add(provider)
        candidate['races'].add(race)

    if year is not None:
        fc_rows = session.execute(select(
            FirstCyclingRaceResult.rider_id, FirstCyclingRider.name, FirstCyclingRider.first_name,
            FirstCyclingRider.last_name, FirstCyclingRace.race_id, FirstCyclingRace.name,
        ).select_from(FirstCyclingRaceResult).join(FirstCyclingRace).outerjoin(
            FirstCyclingRider, FirstCyclingRider.rider_id == FirstCyclingRaceResult.rider_id,
        ).where(
            FirstCyclingRace.season_year == year, FirstCyclingRace.gender == gender,
            FirstCyclingRaceResult.rider_id > 0,
        ).distinct())
        for fc_id, display_name, first, last, race_id, race_name in fc_rows:
            if fc_id not in known_fc:
                name = display_name or ' '.join(part for part in (first, last) if part) or f'Rider #{fc_id}'
                add(('fc', fc_id), name, 'FirstCycling', race_name or f'Race #{race_id}')

        pcs_rows = session.execute(select(
            PcsRider.rider_slug, PcsRider.display_name, PcsRace.name, PcsRiderResult.race_url,
            PcsRiderResult.source_payload['rider_name'].as_string(),
        ).select_from(PcsRiderResult).join(PcsRider).join(
            PcsRace, PcsRace.race_url == func.regexp_replace(PcsRiderResult.race_url, '/[^/]+/?$', ''),
        ).where(
            PcsRace.season_year == year, PcsRace.gender == gender, PcsRiderResult.season == year,
            PcsRiderResult.row_type.in_(('one_day_result', 'stage_result', 'classification')),
        ).distinct())
        for slug, name, race_name, race_url, result_name in pcs_rows:
            pcs_result_names[race_url].add(_name_key(result_name or name, normalize))
            if slug not in known_pcs:
                fc_id = pcs_to_fc.get(slug)
                key = ('fc', fc_id) if fc_id else ('pcs', slug)
                add(key, name or slug, 'ProCyclingStats', race_name)

    legacy_rows = session.execute(select(
        PcsRaceResult.rider_name, PcsRaceResult.race_name, PcsRaceResult.matched_rider_id,
    ).where(PcsRaceResult.namespace_id == namespace_id).distinct())
    for name, race, matched_id in legacy_rows:
        name_key = _name_key(name, normalize)
        if (matched_id not in known_ids and name_key and name_key not in known_names
                and name_key not in pcs_result_names.get(race, ())):
            add(('name', name_key), name, 'ProCyclingStats', race)

    for candidate in candidates.values():
        candidate['sources'] = sorted(candidate['sources'])
        candidate['races'] = sorted(candidate['races'], key=str.casefold)
    return sorted(candidates.values(), key=lambda row: (row['name'].casefold(), row['races']))
