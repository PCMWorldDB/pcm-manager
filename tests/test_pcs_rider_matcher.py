"""PCS matching derives road profile URLs from namespace rider slugs."""
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy_utils import create_database, drop_database

from webapp.extensions import db
from webapp.integrations.cdb.field_configuration import default_rows
from webapp.integrations.pcs import PcsRiderMatcher, _normalize_pcs_rider_path
from webapp.models import Namespace
from webapp.models.ns.base import NamespaceBase
from webapp.models.ns.cdb import Rider


@pytest.fixture
def matcher_namespaces(app):
    root = make_url(os.environ['WORLDDB_TEST_DATABASE_URL'])
    urls, engines, namespaces = [], [], []
    try:
        for label in ('Alpha', 'Beta'):
            url = root.set(database='worlddb_test_' + uuid4().hex)
            create_database(url)
            urls.append(url)
            engine = create_engine(url)
            engines.append(engine)
            NamespaceBase.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(Rider.__table__.insert(), [
                    dict(id=1, first_name=label, last_name='Rider', pcs_slug=label.lower() + '-rider', is_deleted=False),
                    dict(id=2, first_name='Deleted', last_name='Rider', pcs_slug='deleted-rider', is_deleted=True),
                    dict(id=3, first_name='Fallback', last_name='Rider', pcs_slug=None, is_deleted=False),
                    dict(id=4, first_name='Invalid', last_name='Rider', pcs_slug='0', is_deleted=False),
                ])
            namespaces.append(Namespace(name=label, slug=label.lower(), database_name=url.database))
        yield namespaces, engines
    finally:
        for engine in engines:
            engine.dispose()
        for url in reversed(urls):
            drop_database(url)


@pytest.mark.parametrize('href', [
    '/rider/alpha-rider', '/rider/alpha-rider/', '/rider/alpha-rider/road',
    '/rider/alpha-rider/road/', 'https://www.procyclingstats.com/rider/alpha-rider/road',
    'https://procyclingstats.com/rider/alpha-rider?year=2026',
])
def test_result_links_normalize_to_the_road_profile(href):
    assert _normalize_pcs_rider_path(href) == '/rider/alpha-rider/road'


@pytest.mark.parametrize('href', [
    None, '', '/race/alpha-rider', '/rider/0/road', '/rider/alpha-rider/results',
    'https://example.com/rider/alpha-rider/road', '//example.com/rider/alpha-rider',
    'javascript:alert(1)', 'https://[invalid/rider/alpha-rider',
])
def test_non_profile_links_cannot_be_exact_matches(href):
    assert _normalize_pcs_rider_path(href) is None


def test_exact_matches_build_urls_from_slugs_and_stay_in_the_selected_namespace(app, matcher_namespaces):
    namespaces, engines = matcher_namespaces
    assert 'pcs_rider_path' not in Rider.__table__.c
    assert ('rider', 'pcs_rider_path') not in {(row['object'], row['name']) for row in default_rows('PCM2026')}
    with app.app_context():
        for index, namespace in enumerate(namespaces):
            matcher = PcsRiderMatcher(namespace)
            own_slug = namespace.slug + '-rider'
            other_slug = namespaces[1 - index].slug + '-rider'
            for href in (f'/rider/{own_slug}', f'/rider/{own_slug}/road'):
                match = matcher.match('A different display name', href)
                assert match.cyclist_id == 1 and match.score == 1.0
                assert match.method == 'pcs_rider_path_exact'
                assert match.cyclist['pcs_rider_url'] == f'https://www.procyclingstats.com/rider/{own_slug}/road'
                assert 'pcs_rider_path' not in match.cyclist
            assert matcher.match(None, f'/rider/{other_slug}/road').cyclist_id is None
            assert matcher.match(None, '/rider/deleted-rider/road').cyclist_id is None
            assert matcher.match('Deleted Rider').cyclist_id is None
    for engine in engines:
        assert 'pcs_rider_path' not in {column['name'] for column in inspect(engine).get_columns('rider')}


def test_missing_slug_uses_name_fallback_without_inventing_an_exact_source_link(app, matcher_namespaces):
    namespaces, _ = matcher_namespaces
    with app.app_context():
        matcher = PcsRiderMatcher(namespaces[0])
        match = matcher.match('Fallback Rider', '/rider/unrelated-rider/road')
        assert match.cyclist_id == 3 and match.method == 'cdb_cyclist_name_fuzzy'
        assert match.cyclist['pcs_rider_url'] is None
        assert matcher.match(None, '/rider/fallback-rider/road').cyclist_id is None
        assert matcher.match(None, '/rider/0/road').cyclist_id is None


def test_matcher_rejects_wrong_namespace_and_main_connections(app, matcher_namespaces):
    namespaces, engines = matcher_namespaces
    with app.app_context():
        wrong = SimpleNamespace(database_name=namespaces[1].database_name,
                                build_connection_string=lambda: engines[0].url)
        with pytest.raises(ValueError, match='selected namespace'):
            PcsRiderMatcher(wrong).match(None, '/rider/alpha-rider/road')
        main = SimpleNamespace(database_name=db.engines['main'].url.database,
                               build_connection_string=lambda: db.engines['main'].url)
        with pytest.raises(ValueError, match='selected namespace'):
            PcsRiderMatcher(main).match(None, '/rider/alpha-rider/road')


def test_matcher_uses_namespace_slugs_with_legacy_activity_data(app, matcher_namespaces, create_legacy_activity_tables):
    namespaces, engines = matcher_namespaces
    with engines[0].begin() as conn:
        create_legacy_activity_tables(conn)
        conn.execute(text("INSERT INTO activity_monitor_riders (id, pcs_rider_path) VALUES (1, '/rider/monitor-only')"))
    with app.app_context():
        matcher = PcsRiderMatcher(namespaces[0])
        assert matcher.match(None, '/rider/alpha-rider/road').cyclist_id == 1
        assert matcher.match(None, '/rider/monitor-only/road').cyclist_id is None
    with engines[0].connect() as conn:
        assert conn.scalar(text('SELECT pcs_slug FROM rider WHERE id=1')) == 'alpha-rider'
        assert conn.scalar(text('SELECT pcs_rider_path FROM activity_monitor_riders WHERE id=1')) == '/rider/monitor-only'
    with engines[1].connect() as conn:
        assert conn.scalar(text('SELECT pcs_slug FROM rider WHERE id=1')) == 'beta-rider'
