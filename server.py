#!/usr/bin/env python3
"""SkySync server: dashboard, weather, CSV uploads and live aircraft data."""

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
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


def fetch_json(address, timeout=10):
    request = Request(address, headers={
        'User-Agent': 'SkySyncStudentResearchPrototype/1.0',
        'Accept': 'application/json',
    })
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def get_opensky(airport, lat, lon):
    address = (
        'https://opensky-network.org/api/states/all?'
        f'lamin={lat - 0.43:.5f}&lamax={lat + 0.43:.5f}&'
        f'lomin={lon - 0.43:.5f}&lomax={lon + 0.43:.5f}'
    )
    payload = fetch_json(address, timeout=8)
    aircraft = []
    for state in payload.get('states') or []:
        if len(state) < 11 or state[5] is None or state[6] is None:
            continue
        aircraft.append({
            'id': state[0] or '',
            'callsign': (state[1] or '').strip(),
            'lat': state[6],
            'lon': state[5],
            'alt_m': state[7],
            'on_ground': bool(state[8]),
            'speed_ms': state[9],
            'heading': state[10],
        })
    return {
        'source': 'OpenSky Network',
        'airport': airport,
        'time': payload.get('time') or int(time.time()),
        'aircraft': aircraft,
    }


def get_adsb_lol(airport, lat, lon):
    # Radius is in nautical miles; the API supplies live nearby positions.
    address = f'https://api.adsb.lol/v2/point/{lat}/{lon}/45'
    payload = fetch_json(address, timeout=12)
    aircraft = []
    for item in payload.get('ac') or []:
        if item.get('lat') is None or item.get('lon') is None:
            continue
        altitude_ft = item.get('alt_baro')
        on_ground = altitude_ft == 'ground'
        if not isinstance(altitude_ft, (int, float)):
            altitude_ft = item.get('alt_geom')
        speed_knots = item.get('gs')
        aircraft.append({
            'id': item.get('hex', ''),
            'callsign': (item.get('flight') or '').strip(),
            'lat': item['lat'],
            'lon': item['lon'],
            'alt_m': altitude_ft * 0.3048 if isinstance(altitude_ft, (int, float)) else None,
            'on_ground': on_ground,
            'speed_ms': speed_knots * 0.514444 if isinstance(speed_knots, (int, float)) else None,
            'heading': item.get('track'),
        })
    return {
        'source': 'ADSB.lol',
        'airport': airport,
        'time': int(time.time()),
        'aircraft': aircraft,
    } 


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, value):
        raw = json.dumps(value).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def serve_html(self, name):
        raw = (ROOT / name).read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def check_origin(self):
        origin = self.headers.get('Origin')
        host = self.headers.get('Host', '')
        return bool(origin and host and origin in ('http://' + host, 'https://' + host))

    def weather(self, airport):
        if airport not in AIRPORTS:
            return self.send_json(400, {'error': 'Invalid airport.'})
        old = WEATHER_CACHE.get(airport)
        if old and time.time() - old['at'] < 600:
            return self.send_json(200, old['data'])

        lat, lon = AIRPORTS[airport]
        address = (
            f'https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}'
            '&current=temperature_2m,wind_speed_10m,wind_gusts_10m,'
            'wind_direction_10m,visibility,weather_code,precipitation,rain,snowfall'
            '&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=auto'
        )
        try:
            payload = fetch_json(address, timeout=12)
            data = {
                'airport': airport,
                'source': 'Open-Meteo',
                'current': payload.get('current', {}),
                'fetched_at': time.time(),
            }
            WEATHER_CACHE[airport] = {'at': time.time(), 'data': data}
            self.send_json(200, data)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            if old:
                self.send_json(200, {**old['data'], 'stale': True})
            else:
                self.send_json(502, {'error': 'Weather feed is unavailable.'})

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
            self.send_json(200, import_upload(raw))
        except (UnicodeError, ValueError, OSError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})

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

        old = AIRCRAFT_CACHE.get(airport)
        if old and time.time() - old['received_at'] < 120:
            return self.send_json(200, old['value'])
        lat, lon = AIRPORTS[airport]
        try:
            value = get_opensky(airport, lat, lon)
        except (HTTPError, URLError, TimeoutError, ValueError, OSError) as first_error:
            print(f'OpenSky failed for {airport}: {first_error}', flush=True)
            try:
                value = get_adsb_lol(airport, lat, lon)
            except (HTTPError, URLError, TimeoutError, ValueError, OSError) as backup_error:
                print(f'ADSB.lol failed for {airport}: {backup_error}', flush=True)
                if old:
                    return self.send_json(200, {**old['value'], 'stale': True})
                return self.send_json(502, {'error': 'Both live aircraft feeds are unavailable.'})

        AIRCRAFT_CACHE[airport] = {'received_at': time.time(), 'value': value}
        self.send_json(200, value)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '8000'))
    server = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    print(f'SkySync is running on port {port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
