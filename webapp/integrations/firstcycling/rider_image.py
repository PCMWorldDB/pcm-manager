"""Download public FirstCycling rider photos into the shared filestore."""
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request

from webapp.config import get_photos_path


RIDER_IMAGE_ENDPOINT = 'get_rider_image'
FC_RIDER_IMAGE_SYNC = f'firstcycling.{RIDER_IMAGE_ENDPOINT}'
MAX_IMAGE_BYTES = 5_000_000


def valid_image_year(year):
    return type(year) is int and 1900 <= year <= 9999


def rider_image_key(rider_id, season_year):
    if type(rider_id) is not int or rider_id <= 0 or not valid_image_year(season_year):
        raise ValueError('A valid FirstCycling rider ID and namespace year are required')
    return f'{season_year}/{rider_id}.png'


def rider_image_url(rider_id, season_year):
    return f'https://firstcycling.com/img/rider/{rider_image_key(rider_id, season_year)}'


def rider_image_directory():
    return Path(get_photos_path()) / 'firstcycling'


def get_rider_image(rider_id, season_year, *, opener):
    """Fetch one PNG. The queue supplies the HTTP opener and owns retries."""
    request = Request(rider_image_url(rider_id, season_year),
                      headers={'User-Agent': 'WorldDB/1.0', 'Accept': 'image/png'})
    with opener.open(request, timeout=30) as response:
        image = response.read(MAX_IMAGE_BYTES + 1)
    if len(image) > MAX_IMAGE_BYTES:
        raise ValueError('FirstCycling rider image exceeds size limit')
    if not image.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('FirstCycling did not return a PNG image')

    key = rider_image_key(rider_id, season_year)
    destination = rider_image_directory() / key
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(image)
            temporary.close()
            temporary_path.chmod(0o644)
            temporary_path.replace(destination)
        finally:
            temporary_path.unlink(missing_ok=True)
    return {'image_url': f'/static/rider-images/{key}'}
