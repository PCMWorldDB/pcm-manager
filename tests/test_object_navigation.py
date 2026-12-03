"""Object navigation keeps dedicated pages and existing permission boundaries."""
from uuid import uuid4
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup

from webapp.extensions import db
from webapp.models import Role, User
from webapp.web import routes


PATHS = [
    '/teams', '/riders', '/races',
    '/riders/stat-edit-log', '/review', '/teams/review', '/riders/review', '/races/review',
    '/teams/change-log', '/riders/change-log', '/races/change-log',
]


@pytest.mark.parametrize('path', PATHS)
def test_object_pages_require_login(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert '/login' in response.location


@pytest.mark.parametrize('allowed', [True, False])
def test_object_pages_and_permissions(app, client, monkeypatch, allowed):
    with app.app_context():
        user = User(username=uuid4().hex, is_active=True)
        if allowed:
            user.roles.append(Role.query.filter_by(name='stat_editor').one())
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    monkeypatch.setattr(routes, '_get_accessible_namespaces', lambda: [])
    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True
            # Stale tab state must not override a dedicated page URL.
            session['team_panel_state_by_namespace'] = {'none': {'active_method': 'riders'}}
        for path in PATHS:
            response = client.get(path)
            legacy_url = path in ('/teams/review', '/riders/review', '/races/review') or path.endswith('/change-log')
            expected = (302 if legacy_url else 200) if allowed else 403
            assert response.status_code == expected, path
            if allowed:
                if legacy_url:
                    assert urlsplit(response.location).path == '/review'
                    if path.endswith('/change-log'):
                        page = client.get(response.location)
                        assert page.status_code == 200
                        assert b'Select a namespace to view change history.' in page.data
                    continue
                if path.endswith('/review'):
                    assert b'Select a namespace to review' in response.data
                if path == '/review':
                    markup = BeautifulSoup(response.data, 'html.parser')
                    assert markup.select_one('#sidePanel a[aria-label="Review"][aria-current="page"]')
                    assert [link.get_text(strip=True) for link in markup.select('nav[aria-label="Review objects"] a')] == [
                        'Rider', 'Race', 'Team',
                    ]
                    areas = markup.select_one('nav[aria-label="Rider review types"]')
                    assert [link.get_text(strip=True) for link in areas.select('a')] == [
                        'Identity', 'Attributes', 'Stats', 'Onboarding', 'Offboarding', 'Change Log',
                    ]
                    assert areas.select_one('[aria-current="page"]').get_text(strip=True) == 'Stats'
        if allowed:
            for section in ('Teams', 'Riders', 'Races'):
                page = client.get('/' + section.lower())
                markup = BeautifulSoup(page.data, 'html.parser')
                assert markup.select_one('.page-heading h1').get_text(strip=True) == section
                assert not markup.select_one('nav.nav-tabs')
                assert b'>Change Log</a>' not in page.data
            response = client.post('/riders', data={'action': 'apply_filters', 'q': 'Example'})
            assert response.location.endswith('/riders')
            assert client.get('/stats-editor').location.endswith('/races')
            page = BeautifulSoup(client.get('/teams').data, 'html.parser')
            sidebar = page.select_one('#sidePanel')
            assert [label.get_text(strip=True) for label in sidebar.select('.side-panel-label')] == [
                'Data Manager', 'Review', 'Releases', 'Teams', 'Riders', 'Races',
                'Namespaces', 'Settings',
            ]
            assert sidebar.select_one('.panel-menu-divider .side-panel-label').get_text(strip=True) == 'Teams'
            assert sidebar.select_one('#namespaceDropdown[data-bs-toggle="dropdown"]')
            assert not page.select_one('.header-navigation #namespaceDropdown')
            assert page.select_one('#sidebarToggle[aria-controls="sidePanel"]')
            assert page.select_one('#darkModeToggle')
            assert page.select_one('.header-navigation a[aria-label="Account"][data-tooltip="Account"]')
        manager = client.get('/data-manager')
        assert manager.status_code == (200 if allowed else 403)
        if allowed:
            assert b'aria-label="Data Manager" aria-current="page"' in manager.data
    finally:
        with app.app_context():
            db.session.delete(db.session.get(User, user_id))
            db.session.commit()


def test_review_namespace_urls_do_not_fall_back(app, client, monkeypatch):
    with app.app_context():
        user = User(username=uuid4().hex, is_active=True)
        user.roles.append(Role.query.filter_by(name='stat_editor').one())
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    namespaces = [SimpleNamespace(id=index, slug=slug) for index, slug in [(123, 'alpha'), (456, 'beta')]]
    monkeypatch.setattr(routes, '_get_accessible_namespaces', lambda: namespaces)
    try:
        with client.session_transaction() as session:
            session['_user_id'] = str(user_id)
            session['_fresh'] = True
        for namespace in namespaces:
            for section in ['teams', 'riders', 'races']:
                response = client.get(f'/n/{namespace.slug}/{section}/review')
                assert response.status_code == 302
                target = urlsplit(response.location)
                assert target.path == f'/n/{namespace.slug}/review'
                assert parse_qs(target.query) == {'object': [section[:-1]]}
                with client.session_transaction() as session:
                    assert session['selected_namespace_id'] == namespace.id
                response = client.get(f'/n/{namespace.slug}/{section}/change-log')
                assert response.status_code == 302
                target = urlsplit(response.location)
                assert target.path == f'/n/{namespace.slug}/review'
                assert parse_qs(target.query) == {'object': [section[:-1]], 'tab': ['change_log']}
        assert client.get('/n/missing/riders/review').status_code == 404
        assert client.get('/n/missing/review').status_code == 404
        assert client.get('/n/missing/riders/change-log').status_code == 404
    finally:
        with app.app_context():
            db.session.delete(db.session.get(User, user_id))
            db.session.commit()
