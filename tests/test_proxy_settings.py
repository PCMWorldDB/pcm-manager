"""Global proxy permissions, token secrecy, and FirstCycling routing."""

from io import BytesIO
from uuid import uuid4

from webapp.extensions import db
from webapp.integrations.firstcycling.api import FirstCyclingClient
from webapp.models import AuditLog, Role, SiteSettings, User


def _login(client, user_id):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)


def test_proxy_settings_permissions_and_secrecy(app, client):
    with app.app_context():
        manager = User(username=f'proxy-manager-{uuid4().hex}', is_active=True)
        manager.roles.append(Role.query.filter_by(name='integrations_manager').one())
        viewer = User(username=f'proxy-viewer-{uuid4().hex}', is_active=True)
        db.session.add_all([manager, viewer])
        db.session.commit()
        manager_id, viewer_id = manager.id, viewer.id
    try:
        assert client.get('/settings/proxy').status_code == 302
        _login(client, viewer_id)
        assert client.get('/settings/proxy').status_code == 403
        assert client.post('/settings/proxy', data={}).status_code == 403
        assert b'href="/settings/proxy"' not in client.get('/settings').data

        _login(client, manager_id)
        assert b'href="/settings/proxy"' in client.get('/settings').data
        assert client.post('/settings/proxy', data={'proxy_firstcycling_enabled': '1',
                                                    'proxy_firstcycling_url': 'http://localhost/v1/firstcycling',
                                                    'proxy_firstcycling_token': 'sensitive'}).status_code == 200
        with app.app_context():
            assert not db.session.get(SiteSettings, 1).proxy_firstcycling_enabled
        response = client.post('/settings/proxy', data={
            'proxy_firstcycling_enabled': '1',
            'proxy_firstcycling_url': 'https://proxy.example.com/v1/firstcycling',
            'proxy_firstcycling_token': 'sensitive',
        })
        assert response.status_code == 302
        page = client.get('/settings/proxy')
        assert b'sensitive' not in page.data
        assert b'Token saved (ending in tive)' in page.data
        assert page.headers['Cache-Control'] == 'no-store'
        with app.app_context():
            row = db.session.get(SiteSettings, 1)
            assert row.proxy_firstcycling_enabled
            assert row.proxy_firstcycling_token == 'sensitive'
        assert client.post('/settings/proxy', data={
            'proxy_firstcycling_enabled': '1',
            'proxy_firstcycling_url': 'https://proxy.example.com/v1/firstcycling',
        }).status_code == 302
        with app.app_context():
            assert db.session.get(SiteSettings, 1).proxy_firstcycling_token == 'sensitive'
    finally:
        with app.app_context():
            row = db.session.get(SiteSettings, 1)
            row.proxy_firstcycling_enabled = False
            row.proxy_firstcycling_url = None
            row.proxy_firstcycling_token = None
            AuditLog.query.filter_by(action='site_settings_proxy_updated', user_id=manager_id).delete()
            db.session.delete(db.session.get(User, manager_id))
            db.session.delete(db.session.get(User, viewer_id))
            db.session.commit()


def test_firstcycling_requests_switch_to_proxy_and_back(app, monkeypatch):
    from webapp.integrations.firstcycling import api

    requests = []

    class Response(BytesIO):
        status = 200

        def getcode(self):
            return 200

    def open_request(request, timeout):
        requests.append((request.full_url, request.get_header('Authorization'), timeout))
        return Response(b'{"ok": true}')

    monkeypatch.setattr(api, 'urlopen', open_request)
    with app.app_context():
        row = db.session.get(SiteSettings, 1)
        assert row is not None and row.id == 1
        client = FirstCyclingClient(api_path='private-api')
        client.request_delay_seconds = 0
        client._fetch_json('2026/raceCalendar.json')
        row.proxy_firstcycling_enabled = True
        row.proxy_firstcycling_url = 'https://proxy.example.com/v1/firstcycling'
        row.proxy_firstcycling_token = 'test-bearer'
        db.session.commit()
        try:
            client._fetch_json('2026/raceCalendar.json')
            row.proxy_firstcycling_enabled = False
            db.session.commit()
            client._fetch_json('2026/raceCalendar.json')
        finally:
            row.proxy_firstcycling_enabled = False
            row.proxy_firstcycling_url = None
            row.proxy_firstcycling_token = None
            db.session.commit()
    assert requests == [
        ('https://firstcycling.com/private-api/2026/raceCalendar.json', None, 30),
        ('https://proxy.example.com/v1/firstcycling/2026/raceCalendar.json', 'Bearer test-bearer', 30),
        ('https://firstcycling.com/private-api/2026/raceCalendar.json', None, 30),
    ]
