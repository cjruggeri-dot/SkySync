#!/usr/bin/env python3
"""SkySync local server + optional live OpenSky nearby aircraft proxy.

Run: python server.py
Browse: http://localhost:8000
No dependencies; no credentials needed for anonymous OpenSky usage.
The network provider may rate limit or reject anonymous requests.
"""
import json
import os
from operations import import_upload,summary,AIRPORTS as SUPPORTED_AIRPORTS
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

AIRPORTS={
    'KJFK': (40.6413,-73.7781), 'KATL': (33.6407,-84.4277),
    'KLAX': (33.9416,-118.4085), 'KORD': (41.9742,-87.9073),
    'KPHL': (39.8744,-75.2424), 'KUNV': (40.8493,-77.8487),
}
ROOT=Path(__file__).resolve().parent
CACHE={}
WEATHER_CACHE={}


class Handler(BaseHTTPRequestHandler):
    def send_redirect(self, target):
        self.send_response(303)
        self.send_header('Location',target)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length','0')
        self.end_headers()

    def serve_html(self, name):
        raw=(ROOT/name).read_bytes()
        self.send_response(200)
        self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Length',str(len(raw)))
        self.end_headers(); self.wfile.write(raw)

    def check_origin(self):
        origin=self.headers.get('Origin')
        host=self.headers.get('Host','')
        return bool(origin and host and origin in ('http://'+host,'https://'+host))

    def weather(self, airport):
        if airport not in AIRPORTS:
            self.send_json(400,{'error':'Invalid airport.'});return
        old=WEATHER_CACHE.get(airport)
        if old and time.time()-old['at']<600:
            self.send_json(200,old['data']);return
        lat,lon=AIRPORTS[airport]
        address=(f'https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}'
          '&current=temperature_2m,wind_speed_10m,wind_gusts_10m,wind_direction_10m,visibility,weather_code,precipitation,rain,snowfall'
          '&temperature_unit=fahrenheit&wind_speed_unit=mph&timezone=auto')
        try:
            req=Request(address,headers={'User-Agent':'SkySyncStudentProject/1.0'})
            with urlopen(req,timeout=12) as response:
                payload=json.load(response)
            data={'airport':airport,'source':'Open-Meteo','current':payload.get('current',{}),'fetched_at':time.time()}
            WEATHER_CACHE[airport]={'at':time.time(),'data':data}
            self.send_json(200,data)
        except (HTTPError,URLError,TimeoutError,OSError,ValueError):
            if old:
                self.send_json(200,{**old['data'],'stale':True})
            else:
                self.send_json(502,{'error':'Weather feed is unavailable.'})

    def send_json(self, code, value):
        raw=json.dumps(value).encode('utf-8')
        self.send_response(code); self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_POST(self):
        path=urlparse(self.path).path
        if not self.check_origin():
            self.send_json(403,{'error':'Request not allowed.'});return
        if path!='/api/operations/import':
            self.send_json(404,{'error':'Not found'});return
        try:
            length=int(self.headers.get('Content-Length','0'))
            if length<1 or length>2_000_000:
                self.send_json(413,{'error':'CSV must be 1 byte to 2 MB'});return
            raw=self.rfile.read(length).decode('utf-8-sig')
            result=import_upload(raw)
            self.send_json(200,result)
        except (UnicodeError,ValueError,OSError) as exc:
            self.send_json(400,{'error':str(exc)[:300]})

    def do_GET(self):
        url=urlparse(self.path)
        if url.path in ('/','/index.html'):
            return self.serve_html('index.html')
        if url.path=='/api/weather':
            airport=parse_qs(url.query).get('airport',['KJFK'])[0].upper()
            return self.weather(airport)
        if url.path=='/api/operations':
            airport=parse_qs(url.query).get('airport',['KJFK'])[0].upper()
            if airport not in SUPPORTED_AIRPORTS:
                self.send_json(400,{'error':'Unsupported airport'});return
            try:self.send_json(200,summary(airport))
            except (ValueError,OSError) as exc:self.send_json(400,{'error':str(exc)[:300]})
            return
        if url.path!='/api/aircraft':
            self.send_json(404,{'error':'Not found'});return
        airport=parse_qs(url.query).get('airport',['KJFK'])[0].upper()
        if airport not in AIRPORTS:
            self.send_json(400,{'error':'Invalid airport selection'});return
        if airport in CACHE and time.time()-CACHE[airport]['received_at']<120:
            self.send_json(200,CACHE[airport]['value']);return
        lat,lon=AIRPORTS[airport]
        url_api=(f'https://opensky-network.org/api/states/all?'
                 f'lamin={lat-.43:.5f}&lamax={lat+.43:.5f}&'
                 f'lomin={lon-.43:.5f}&lomax={lon+.43:.5f}')
        try:
            req=Request(url_api,headers={'User-Agent':'SkySyncStudentResearchPrototype/1.0'})
            with urlopen(req,timeout=12) as response:
                payload=json.load(response)
            aircraft=[]
            for a in payload.get('states') or []:
                # OpenSky state layout: icao24, callsign, origin_country, time_position,
                # last_contact, longitude, latitude, baro_altitude, on_ground,
                # velocity, true_track, vertical_rate, sensors, geo_altitude, squawk, spi, position_source
                if len(a)<10 or a[5] is None or a[6] is None: continue
                aircraft.append({'id':a[0] or '', 'callsign':(a[1] or '').strip(),
                   'lat':a[6],'lon':a[5],'alt_m':a[7], 'on_ground':bool(a[8]),
                   'speed_ms':a[9], 'heading':a[10] if len(a)>10 else None})
            value={'source':'OpenSky Network','airport':airport,'time':payload.get('time') or int(time.time()),'aircraft':aircraft}
            CACHE[airport]={'received_at':time.time(),'value':value}
            self.send_json(200,value)
        except HTTPError as exc:
            self.send_json(502,{'error':f'OpenSky returned HTTP {exc.code}; anonymous data may be rate-limited or unavailable.'})
        except (URLError,TimeoutError,ValueError, OSError) as exc:
            self.send_json(502,{'error':f'OpenSky request failed: {str(exc)[:160]}'})

if __name__=='__main__':
    server=ThreadingHTTPServer((os.getenv('SKYSYNC_HOST','127.0.0.1'),int(os.getenv('PORT','8000'))),Handler)
    print('SkySync is running: http://localhost:8000')
    print('Press Ctrl+C to stop. For classroom demonstration only.')
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()

