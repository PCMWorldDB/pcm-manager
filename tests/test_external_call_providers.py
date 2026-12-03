"""Synthetic HTTP fixtures for the independent external call providers."""
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from io import BytesIO
from urllib.error import HTTPError

import pytest

from webapp import worker as providers


def test_fc_rider_image_is_saved_and_served_from_shared_photos(app, client, tmp_path, monkeypatch):
    png = b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j6qkAAAAASUVORK5CYII=')
    response_body = png

    class Opener:
        def open(self, req, timeout):
            assert req.full_url == 'https://firstcycling.com/img/rider/2026/45992.png'
            assert req.get_header('Accept') == 'image/png'
            assert timeout == 30
            return BytesIO(response_body)

    monkeypatch.setitem(app.config, 'FILESTORE_ROOT', str(tmp_path))
    monkeypatch.setattr(providers, 'build_opener', lambda *args: Opener())
    params = {'rider_id': 45992, 'season_year': 2026}
    with app.app_context():
        result = providers.fetch_fc_image(params)
        response_body = b'<html>Cloudflare error</html>'
        with pytest.raises(ValueError, match='did not return a PNG'):
            providers.fetch_fc_image(params)

    assert result == {'image_url': '/static/rider-images/2026/45992.png'}
    assert (tmp_path / 'photos/firstcycling/2026/45992.png').read_bytes() == png
    response = client.get(result['image_url'])
    assert response.status_code == 200 and response.data == png
    assert response.mimetype == 'image/png'
    assert response.cache_control.public and response.cache_control.max_age == 86400
    assert client.get(result['image_url'], headers={'If-None-Match': response.headers['ETag']}).status_code == 304
    assert client.get('/static/rider-images/2025/45992.png').status_code == 404


@pytest.mark.parametrize('code', [403, 429, 503])
def test_fc_rider_image_honors_retry_after(monkeypatch, code):
    class Opener:
        def open(self, req, timeout):
            raise HTTPError(req.full_url, code, 'busy', {'Retry-After': '180'}, None)

    monkeypatch.setattr(providers, 'build_opener', lambda *args: Opener())
    with pytest.raises(providers.RetryableFetch) as error:
        providers.fetch_fc_image({'rider_id': 45992, 'season_year': 2026})
    assert error.value.delay == 180 and error.value.http_status == code


def test_pcs_profile_fetch(monkeypatch):
    html = b'''<h1>Test Rider</h1><link rel="canonical" href="https://www.procyclingstats.com/rider/test-rider">
    <table class="rdrResults"><tr><th>Date</th><th>Result</th><th>Race</th></tr>
    <tr><td>12.04</td><td>DNF</td><td><a href="/race/test-race-2025">Test Race</a></td></tr></table>'''
    class Opener:
        def open(self, req, timeout):
            assert req.full_url == 'https://www.procyclingstats.com/rider/test-rider/road'
            assert req.get_header('User-agent') == providers.PCS_USER_AGENT
            assert req.get_header('Accept') == 'text/html'
            assert timeout == 30
            return BytesIO(html)
    monkeypatch.setattr(providers, 'build_opener', lambda *args: Opener())
    result = providers.fetch_profile('pcs', 'https://www.procyclingstats.com/rider/test-rider/road')
    assert result['profile']['canonical_slug'] == 'test-rider'
    assert result['rows'][0]['result'] == 'DNF'
    assert result['rows'][0]['year'] == 2025


def test_pcs_race_fetch_uses_browser_user_agent(monkeypatch):
    class Opener:
        def open(self, req, timeout):
            assert req.get_header('User-agent') == providers.PCS_USER_AGENT
            assert req.get_header('Accept') == 'text/html'
            assert timeout == 30
            return BytesIO(b'<html></html>')

    monkeypatch.setattr(providers, 'build_opener', lambda *args: Opener())
    assert providers.fetch_pcs_html('https://www.procyclingstats.com/race/test/2026') == b'<html></html>'


@pytest.mark.parametrize('code', [403, 429, 503])
def test_pcs_retry_after(monkeypatch, code):
    class Opener:
        def open(self, req, timeout):
            raise HTTPError(req.full_url, code, 'busy', {'Retry-After': '180'}, None)
    monkeypatch.setattr(providers, 'build_opener', lambda *args: Opener())
    with pytest.raises(providers.RetryableFetch) as error:
        providers.fetch_profile('pcs', 'https://www.procyclingstats.com/rider/test-rider/road')
    assert error.value.delay == 180 and error.value.http_status == code
    future = datetime.now(timezone.utc) + timedelta(seconds=180)
    assert 175 <= providers.retry_after(format_datetime(future)) <= 180


def test_pcs_fetch_rejects_noncanonical_url(monkeypatch):
    monkeypatch.setattr(providers, 'build_opener', lambda *args: pytest.fail('must reject URL before fetching'))
    with pytest.raises(ValueError, match='canonical PCS rider profile URL'):
        providers.fetch_profile('pcs', 'https://www.procyclingstats.com/rider/../race/road')


@pytest.mark.parametrize('phase', ['read', 'parse'])
def test_pcs_200_processing_errors_are_terminal(monkeypatch, phase):
    class Response(BytesIO):
        status = 200

        def read(self, size):
            if phase == 'read':
                raise TimeoutError('Read timed out after HTTP 200')
            return super().read(size)

    class Opener:
        def open(self, req, timeout):
            return Response(b'<html></html>')

    def fail_parse(html):
        raise ValueError('Could not parse HTTP 200 response')

    monkeypatch.setattr(providers, 'build_opener', lambda *args: Opener())
    monkeypatch.setattr(providers, 'parse_pcs_profile', fail_parse)
    with pytest.raises(providers.ProfileProcessingError) as error:
        providers.fetch_profile('pcs', 'https://www.procyclingstats.com/rider/test-rider/road')
    assert error.value.http_status == 200


def test_fc_uses_no_pcs_delay_or_internal_retries(monkeypatch):
    from webapp.integrations.firstcycling.api import FirstCyclingClient
    class Client:
        def __init__(self):
            self.request_delay_seconds = 99
            self.retry_attempts = 99
        def get_rider(self, rider_id):
            assert rider_id == 7
            assert self.request_delay_seconds == self.retry_attempts == 0
            return {'name': 'FC Rider'}, 'redacted'
    monkeypatch.setattr('webapp.integrations.firstcycling.api.FirstCyclingClient', Client)
    assert providers.fetch_profile('firstcycling', {'rider_id': 7}) == {'name': 'FC Rider'}
    assert FirstCyclingClient is not Client
