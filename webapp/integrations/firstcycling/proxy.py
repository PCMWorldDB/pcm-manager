"""Global FirstCycling proxy settings."""

from urllib.parse import urlsplit

from webapp.extensions import db
from webapp.models.main.site_settings import SiteSettings


def validate_proxy_url(value):
    """Accept only a full HTTPS endpoint root without embedded credentials."""
    url = (value or '').strip().rstrip('/')
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not parsed.path.startswith('/v1/firstcycling')):
        raise ValueError('Enter an HTTPS proxy URL ending in /v1/firstcycling')
    if parsed.path != '/v1/firstcycling':
        raise ValueError('Enter an HTTPS proxy URL ending in /v1/firstcycling')
    return url


def proxy_configuration():
    """Read the main database on each call so workers see settings changes."""
    with db.engines['main'].connect() as conn:
        row = conn.execute(db.select(SiteSettings.__table__).where(SiteSettings.id == 1)).mappings().one()
    if not row['proxy_firstcycling_enabled']:
        return None
    if not row['proxy_firstcycling_url'] or not row['proxy_firstcycling_token']:
        raise ValueError('FirstCycling proxy is enabled without a URL and token')
    url = validate_proxy_url(row['proxy_firstcycling_url'])
    return url, row['proxy_firstcycling_token']
