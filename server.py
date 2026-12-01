#!/usr/bin/env python3
"""SkySync dashboard server: live aircraft, weather, and CSV operations."""

import json
import os
import time
import threading
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from operations import import_upload, summary, AIRPORTS as SUPPORTED_AIRPORTS

AIRPORTS = {
    'KJFK': (40.6413, -73.7781),
    'KATL': (33.6407, -84.4277),
    'KLAX': (33.9416, -118.4085),
    'KORD': (41.9742, -87.9073),
    'KPHL': (39.8744, -75.2424),
    'KUNV': (40.8493, -77.8487),
}
ROOT = Path(__file__).resolve().parent
AIRCRAFT_CACHE = {}
WEATHER_CACHE = {}
# Provider cooldowns prevent repeated API calls after timeouts and HTTP 429s.
PROVIDER_NEXT_TRY = {'adsb.fi': 0.0, 'OpenSky Network': 0.0, 'ADSB.lol': 0.0}
AIRCRAFT_NEXT_TRY = {}
LOCK = threading.RLock()
AIRCRAFT_LOCKS = {name: threading.Lock() for name in AIRPORTS}
WEATHER_LOCKS = {name: threading.Lock() for name in AIRPORTS}
AIRCRAFT_CACHE_SECONDS = 180
WEATHER_CACHE_SECONDS = 600

# OpenSky OAuth2 credentials may be set as private Render environment variables.
# Never commit a client secret into this source file.
OPENSKY_TOKEN_URL = (
    'https://auth.opensky-network.org/auth/realms/opensky-network/'
    'protocol/openid-connect/token'
)
OPENSKY_TOKEN = None
OPENSKY_TOKEN_EXPIRES = 0.0
OPENSKY_TOKEN_LOCK = threading.Lock()


def opensky_token(force_refresh=False):
    """Get and cache an OAuth2 access token using the client credentials flow."""
    global OPENSKY_TOKEN, OPENSKY_TOKEN_EXPIRES
    client_id = os.environ.get('OPENSKY_CLIENT_ID', '').strip()
    client_secret = os.environ.get('OPENSKY_CLIENT_SECRET', '').strip()
    if not client_id or not client_secret:
        return None  # Allow anonymous requests until credentials are configured.
    with OPENSKY_TOKEN_LOCK:
        if not force_refresh and OPENSKY_TOKEN and time.time() < OPENSKY_TOKEN_EXPIRES:
            return OPENSKY_TOKEN
        form = urlencode({
            'grant_type': 'client_credentials',
            'client_id': client_id,
            'client_secret': client_secret,
        }).encode('utf-8')
        request = Request(
            OPENSKY_TOKEN_URL,
            data=form,
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'Accept': 'application/json',
                'User-Agent': 'SkySyncStudentResearchPrototype/1.0',
            },
            method='POST',
        )
        print('OpenSky diagnostic: requesting OAuth token', flush=True)
        with urlopen(request, timeout=12) as response:
            token_data = json.load(response)
        print('OpenSky diagnostic: OAuth token received', flush=True)
        token = token_data.get('access_token')
        if not token:
            raise ValueError('OpenSky authentication returned no access token')
        lifetime = max(60, int(token_data.get('expires_in', 1800)))
        OPENSKY_TOKEN = token
        OPENSKY_TOKEN_EXPIRES = time.time() + lifetime - 30
        return OPENSKY_TOKEN


def fetch_json(address, timeout=6, extra_headers=None):
    headers = {
        'User-Agent': 'SkySyncStudentResearchPrototype/1.0',
        'Accept': 'application/json',
    }
    if extra_headers:
        headers.update(extra_headers)
    request = Request(address, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def get_opensky(airport, lat, lon):
    address = (
        'https://opensky-network.org/api/states/all?'
        f'lamin={lat - 0.43:.5f}&lamax={lat + 0.43:.5f}&'
        f'lomin={lon - 0.43:.5f}&lomax={lon + 0.43:.5f}'
    )
    print('OpenSky diagnostic: starting aircraft request', flush=True)
    token = opensky_token()
    print('OpenSky diagnostic: using authenticated request' if token else 'OpenSky diagnostic: using anonymous request (credentials missing)', flush=True)
    headers = {'Authorization': f'Bearer {token}'} if token else None
    try:
        print('OpenSky diagnostic: requesting aircraft positions', flush=True)
        payload = fetch_json(address, timeout=12, extra_headers=headers)
        print('OpenSky diagnostic: aircraft response received', flush=True)
    except HTTPError as exc:
        # A token can expire early or be revoked. Re-authenticate once on 401.
        if exc.code != 401 or not token:
            raise
        token = opensky_token(force_refresh=True)
        payload = fetch_json(
            address, timeout=12,
            extra_headers={'Authorization': f'Bearer {token}'},
        )
    aircraft = []
    for state in payload.get('states') or []:
        if len(state) < 11 or state[5] is None or state[6] is None:
            continue
        aircraft.append({
            'id': state[0] or '',
            'callsign': (state[1] or '').strip(),
            'lat': state[6], 'lon': state[5],
            'alt_m': state[7],
            'on_ground': bool(state[8]),
            'speed_ms': state[9],
            'heading': state[10],
        })
    return {'source': 'OpenSky Network', 'airport': airport,
            'time': payload.get('time') or int(time.time()), 'aircraft': aircraft}




def parse_adsb_aircraft(payload, airport, source):
    """Normalize ADS-B v2/v3 aircraft records for the existing SkySync map."""
    if not isinstance(payload, dict) or not isinstance(payload.get('ac'), list):
        raise ValueError(f'{source} returned an unexpected response')
    aircraft = []
    for item in payload['ac']:
        if not isinstance(item, dict) or item.get('lat') is None or item.get('lon') is None:
            continue
        altitude_ft = item.get('alt_baro')
        on_ground = altitude_ft == 'ground'
        if not isinstance(altitude_ft, (int, float)):
            altitude_ft = item.get('alt_geom')
        speed_knots = item.get('gs')
        aircraft.append({
            'id': item.get('hex', ''),
            'callsign': (item.get('flight') or '').strip(),
            'lat': item['lat'], 'lon': item['lon'],
            'alt_m': altitude_ft * 0.3048 if isinstance(altitude_ft, (int, float)) else None,
            'on_ground': on_ground,
            'speed_ms': speed_knots * 0.514444 if isinstance(speed_knots, (int, float)) else None,
            'heading': item.get('track'),
        })
    return {'source': source, 'airport': airport,
            'time': int(time.time()), 'aircraft': aircraft}


def get_adsb_fi(airport, lat, lon):
    """Public non-commercial adsb.fi v3 nearby aircraft feed (45 nautical miles)."""
    address = f'https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/45'
    payload = fetch_json(address, timeout=9)
    return parse_adsb_aircraft(payload, airport, 'adsb.fi')

def get_adsb_lol(airport, lat, lon):
    address = f'https://api.adsb.lol/v2/lat/{lat}/lon/{lon}/dist/45'
    key = os.environ.get('ADSB_LOL_API_KEY', '').strip()
    headers = {'x-api-key': key} if key else None
    payload = fetch_json(address, timeout=7, extra_headers=headers)
    return parse_adsb_aircraft(payload, airport, 'ADSB.lol')


def cooldown_seconds(error):
    if isinstance(error, HTTPError) and error.code == 429:
        # Respect Retry-After, whether seconds or an HTTP date.
        raw = (error.headers.get('Retry-After') or '').strip()
        try:
            seconds = float(raw)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(raw).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                seconds = 3600
        return max(60, min(86400, int(seconds)))
    if isinstance(error, HTTPError) and error.code in (401, 403):
        return 1800
    return 180


def aircraft_snapshot(airport):
    """Query providers with shared cooldowns; never label old data as live."""
    now = time.time()
    with LOCK:
        previous = AIRCRAFT_CACHE.get(airport)
        if previous and now - previous['received_at'] < AIRCRAFT_CACHE_SECONDS:
            return 200, previous['value']
        if now < AIRCRAFT_NEXT_TRY.get(airport, 0):
            return 503, {'error': 'Live aircraft feeds are temporarily unavailable. Try again later.'}

    with AIRCRAFT_LOCKS[airport]:
        now = time.time()
        with LOCK:
            previous = AIRCRAFT_CACHE.get(airport)
            if previous and now - previous['received_at'] < AIRCRAFT_CACHE_SECONDS:
                return 200, previous['value']
            if now < AIRCRAFT_NEXT_TRY.get(airport, 0):
                return 503, {'error': 'Live aircraft feeds are temporarily unavailable. Try again later.'}

        lat, lon = AIRPORTS[airport]
        # Prefer the public adsb.fi feed. OpenSky OAuth and ADSB.lol are fallback
        # sources, so a slow auth server no longer delays successful map loads.
        providers = [('adsb.fi', get_adsb_fi),
                     ('OpenSky Network', get_opensky),
                     ('ADSB.lol', get_adsb_lol)]
        earliest_retry = []
        for name, provider in providers:
            with LOCK:
                eligible = PROVIDER_NEXT_TRY[name]
            if time.time() < eligible:
                earliest_retry.append(eligible)
                continue
            try:
                value = provider(airport, lat, lon)
                with LOCK:
                    PROVIDER_NEXT_TRY[name] = 0
                    AIRCRAFT_CACHE[airport] = {'received_at': time.time(), 'value': value}
                    AIRCRAFT_NEXT_TRY[airport] = 0
                return 200, value
            except (HTTPError, URLError, TimeoutError, OSError, ValueError, TypeError) as exc:
                next_try = time.time() + cooldown_seconds(exc)
                with LOCK:
                    PROVIDER_NEXT_TRY[name] = next_try
                earliest_retry.append(next_try)
                print(f'{name} failed for {airport}: {exc}; cooldown active', flush=True)

        # Avoid hammering providers or holding browser connections open.
        with LOCK:
            AIRCRAFT_NEXT_TRY[airport] = min(earliest_retry) if earliest_retry else time.time() + 180
        return 503, {'error': 'Live aircraft feeds are temporarily unavailable. Try again later.'}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, value, send_body=True):
        raw = json.dumps(value).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        if send_body:
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def serve_html(self, name, send_body=True):
        try:
            raw = (ROOT / name).read_bytes()
            # adsb.fi terms require a visible attribution link.
            if name == 'index.html':
                credit = (b'<div style="position:fixed;bottom:8px;right:12px;'
                          b'font:11px Arial,sans-serif;background:#ffffffed;'
                          b'padding:3px 6px;border-radius:4px;z-index:9999">'
                          b'Aircraft data: <a href="https://adsb.fi/" '
                          b'target="_blank" rel="noopener noreferrer">adsb.fi</a>'
                          b'</div>')
                raw = raw.replace(b'</body>', credit + b'</body>')
        except OSError:
            return self.send_json(500, {'error': 'Dashboard file not found.'}, send_body)
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        if send_body:
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def check_origin(self):
        origin = self.headers.get('Origin')
        host = self.headers.get('Host', '')
        return bool(origin and host and origin in ('http://' + host, 'https://' + host))

    def weather(self, airport):
        if airport not in AIRPORTS:
            return self.send_json(400, {'error': 'Invalid airport.'})
        with WEATHER_LOCKS[airport]:
            old = WEATHER_CACHE.get(airport)
            now = time.time()
            if old and now - old['at'] < WEATHER_CACHE_SECONDS:
                return self.send_json(200, old['data'])
            # Do not retry weather on every page reload during an outage.
            if old and now < old.get('next_try', 0):
                return self.send_json(200, {**old['data'], 'stale': True})
            if not old and now < getattr(self.server, 'weather_retry', {}).get(airport, 0):
                return self.send_json(503, {'error': 'Weather feed temporarily unavailable.'})
            lat, lon = AIRPORTS[airport]
            address = (
                f'https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}'
                '&current=temperature_2m,wind_speed_10m,wind_gusts_10m,'
                'wind_direction_10m,visibility,weather_code,precipitation,rain,snowfall'
                '&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=auto'
            )
            try:
                payload = fetch_json(address, timeout=6)
                data = {'airport': airport, 'source': 'Open-Meteo',
                        'current': payload.get('current', {}), 'fetched_at': time.time()}
                WEATHER_CACHE[airport] = {'at': time.time(), 'data': data}
                return self.send_json(200, data)
            except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
                print(f'Weather failed for {airport}: {exc}', flush=True)
                if old:
                    old['next_try'] = time.time() + 180
                    return self.send_json(200, {**old['data'], 'stale': True})
                self.server.weather_retry[airport] = time.time() + 180
                return self.send_json(503, {'error': 'Weather feed temporarily unavailable.'})

    def do_HEAD(self):
        request = urlparse(self.path)
        if request.path in ('/', '/index.html'):
            return self.serve_html('index.html', send_body=False)
        return self.send_json(404, {'error': 'Not found'}, send_body=False)

    def do_POST(self):
        path = urlparse(self.path).path
        if not self.check_origin():
            return self.send_json(403, {'error': 'Request not allowed.'})
        if path != '/api/operations/import':
            return self.send_json(404, {'error': 'Not found'})
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 1 or length > 2_000_000:
                return self.send_json(413, {'error': 'CSV must be 1 byte to 2 MB'})
            raw = self.rfile.read(length).decode('utf-8-sig')
            return self.send_json(200, import_upload(raw))
        except (UnicodeError, ValueError, OSError) as exc:
            return self.send_json(400, {'error': str(exc)[:300]})

    def do_GET(self):
        request = urlparse(self.path)
        if request.path in ('/', '/index.html'):
            return self.serve_html('index.html')
        airport = parse_qs(request.query).get('airport', ['KJFK'])[0].upper()
        if request.path == '/api/weather':
            return self.weather(airport)
        if request.path == '/api/operations':
            if airport not in SUPPORTED_AIRPORTS:
                return self.send_json(400, {'error': 'Unsupported airport'})
            try:
                return self.send_json(200, summary(airport))
            except (ValueError, OSError) as exc:
                return self.send_json(400, {'error': str(exc)[:300]})
        if request.path != '/api/aircraft':
            return self.send_json(404, {'error': 'Not found'})
        if airport not in AIRPORTS:
            return self.send_json(400, {'error': 'Invalid airport selection'})
        code, data = aircraft_snapshot(airport)
        return self.send_json(code, data)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8000'))
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    server.weather_retry = {}
    print(f'SkySync is running on port {port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

